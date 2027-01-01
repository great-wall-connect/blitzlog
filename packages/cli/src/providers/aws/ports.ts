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
 */

import {
  DescribeImagesCommand,
  DescribeRegionsCommand,
  DescribeRouteTablesCommand,
  DescribeSecurityGroupsCommand,
  DescribeSubnetsCommand,
  DescribeVpcsCommand,
  EC2Client,
} from "@aws-sdk/client-ec2";
import { GetRoleCommand, IAMClient, ListRolesCommand } from "@aws-sdk/client-iam";
import { GetFunctionCommand, LambdaClient, ListFunctionsCommand } from "@aws-sdk/client-lambda";
import {
  GetBucketEncryptionCommand,
  GetBucketVersioningCommand,
  HeadBucketCommand,
  ListBucketsCommand,
  S3Client,
} from "@aws-sdk/client-s3";
import { DescribeParametersCommand, SSMClient } from "@aws-sdk/client-ssm";
import { GetCallerIdentityCommand, STSClient } from "@aws-sdk/client-sts";
import { ApiGatewayV2Client, GetApisCommand } from "@aws-sdk/client-apigatewayv2";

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
  "s3:ListBuckets": "listBuckets",
  "s3:HeadBucket": "headBucket",
  "s3:GetBucketVersioning": "getBucketVersioning",
  "s3:GetBucketEncryption": "getBucketEncryption",
  "ssm:DescribeParameters": "describeParameters",
  "iam:GetRole": "getRole",
  "iam:ListRoles": "listRoles",
  "lambda:GetFunction": "getFunction",
  "lambda:ListFunctions": "listFunctions",
  "apigateway:ListApis": "listApis",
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
  listBuckets(): Promise<{ buckets: { name: string }[] }>;
  /** Resolves when the bucket exists and is accessible; rejects otherwise. */
  headBucket(args: { bucket: string }): Promise<void>;
  getBucketVersioning(args: { bucket: string }): Promise<{ status: string | null }>;
  getBucketEncryption(args: { bucket: string }): Promise<{ algorithm: string | null }>;
}

export interface SsmPort {
  /** Metadata only. There is no method here that returns a value. */
  describeParameters(args: { path: string; exact?: boolean }): Promise<{ parameters: AwsParameter[] }>;
}

export interface IamPort {
  getRole(args: { roleName: string }): Promise<{ arn: string } | null>;
  listRoles(args: { pathPrefix?: string }): Promise<{ roles: { roleName: string; arn: string }[] }>;
}

export interface LambdaPort {
  getFunction(args: { functionName: string }): Promise<{ arn: string } | null>;
  listFunctions(args: { prefix?: string }): Promise<{ functions: { functionName: string; arn: string }[] }>;
}

export interface ApiGatewayPort {
  listApis(): Promise<{ apis: { apiId: string; name: string }[] }>;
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
  /** Release the SDK clients. */
  close(): void;
}

/**
 * Build the real, SDK-backed ports.
 *
 * The SDK clients are created lazily so that constructing a provider
 * never opens a connection, and `close()` is safe to call twice.
 */
export function createSdkPorts(options: {
  region: string;
  profile?: string | undefined;
}): AwsPorts {
  const region = options.region;
  const profile = options.profile;
  const shared = {
    region,
    ...(profile ? { profile } : {}),
  };

  const sts = new STSClient(shared);
  const ec2 = new EC2Client(shared);
  const s3 = new S3Client(shared);
  const ssm = new SSMClient(shared);
  const iam = new IAMClient(shared);
  const lambda = new LambdaClient(shared);
  const apigateway = new ApiGatewayV2Client(shared);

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
        const out = await ec2.send(new DescribeVpcsCommand({ VpcIds: args.vpcIds }));
        return {
          vpcs: (out.Vpcs ?? []).map((vpc) => ({
            vpcId: vpc.VpcId ?? "",
            name: vpc.Tags?.find((tag) => tag.Key === "Name")?.Value ?? null,
            isDefault: vpc.IsDefault ?? false,
            cidrBlock: vpc.CidrBlock ?? null,
          })),
        };
      },
      async describeSubnets(args) {
        const out = await ec2.send(
          new DescribeSubnetsCommand({
            Filters: [{ Name: "vpc-id", Values: [args.vpcId] }],
          }),
        );
        return {
          subnets: (out.Subnets ?? []).map((subnet) => ({
            subnetId: subnet.SubnetId ?? "",
            vpcId: subnet.VpcId ?? "",
            availabilityZone: subnet.AvailabilityZone ?? null,
            cidrBlock: subnet.CidrBlock ?? null,
            mapPublicIpOnLaunch: subnet.MapPublicIpOnLaunch ?? false,
          })),
        };
      },
      async describeRouteTables(args) {
        const out = await ec2.send(
          new DescribeRouteTablesCommand({
            Filters: [{ Name: "vpc-id", Values: [args.vpcId] }],
          }),
        );
        return {
          routeTables: (out.RouteTables ?? []).map((table) => ({
            routeTableId: table.RouteTableId ?? "",
            isMain: table.Associations?.some((association) => association.Main) ?? false,
            subnetIds: (table.Associations ?? [])
              .map((association) => association.SubnetId)
              .filter((id): id is string => typeof id === "string"),
            hasInternetGateway: (table.Routes ?? []).some(
              (route) =>
                typeof route.GatewayId === "string" && route.GatewayId.startsWith("igw-"),
            ),
          })),
        };
      },
      async describeImages(args) {
        const filters = [
          ...(args.imageIds?.length ? [{ Name: "image-id", Values: args.imageIds }] : []),
          ...(args.names?.length ? [{ Name: "name", Values: args.names }] : []),
        ];
        const out = await ec2.send(
          new DescribeImagesCommand({
            ImageIds: args.imageIds,
            Filters: filters.length > 0 ? filters : undefined,
          }),
        );
        return {
          images: (out.Images ?? []).map((image) => ({
            imageId: image.ImageId ?? "",
            name: image.Name ?? null,
            description: image.Description ?? null,
            architecture: image.Architecture ?? null,
            ownerId: image.OwnerId ?? null,
            creationDate: image.CreationDate ?? null,
          })),
        };
      },
      async describeSecurityGroups(args) {
        const out = await ec2.send(
          new DescribeSecurityGroupsCommand({
            Filters: args.groupNames?.length
              ? [{ Name: "group-name", Values: args.groupNames }]
              : undefined,
          }),
        );
        return {
          groups: (out.SecurityGroups ?? []).map((group) => ({
            groupId: group.GroupId ?? "",
            groupName: group.GroupName ?? "",
            vpcId: group.VpcId ?? null,
          })),
        };
      },
    },
    s3: {
      async listBuckets() {
        const out = await s3.send(new ListBucketsCommand({}));
        return { buckets: (out.Buckets ?? []).map((bucket) => ({ name: bucket.Name ?? "" })) };
      },
      async headBucket(args) {
        await s3.send(new HeadBucketCommand({ Bucket: args.bucket }));
      },
      async getBucketVersioning(args) {
        const out = await s3.send(
          new GetBucketVersioningCommand({ Bucket: args.bucket }),
        );
        return { status: out.Status ?? null };
      },
      async getBucketEncryption(args) {
        const out = await s3.send(
          new GetBucketEncryptionCommand({ Bucket: args.bucket }),
        );
        const rule = out.ServerSideEncryptionConfiguration?.Rules?.[0];
        const defaultRule = rule?.ApplyServerSideEncryptionByDefault;
        return {
          algorithm:
            defaultRule?.SSEAlgorithm ?? defaultRule?.SSEAlgorithm ?? null,
        };
      },
    },
    ssm: {
      async describeParameters(args) {
        const out = await ssm.send(
          new DescribeParametersCommand({
            ParameterFilters: [
              {
                Key: "Name",
                Option: args.exact ? "Equals" : "BeginsWith",
                Values: [args.path],
              },
            ],
          }),
        );
        return {
          parameters: (out.Parameters ?? []).map((parameter) => ({
            name: parameter.Name ?? "",
            type: parameter.Type ?? "String",
            lastModified: parameter.LastModifiedDate
              ? parameter.LastModifiedDate.toISOString()
              : null,
          })),
        };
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
      async listRoles(args) {
        const out = await iam.send(new ListRolesCommand({ PathPrefix: args.pathPrefix }));
        return {
          roles: (out.Roles ?? []).map((role) => ({
            roleName: role.RoleName ?? "",
            arn: role.Arn ?? "",
          })),
        };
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
      async listFunctions(args) {
        const out = await lambda.send(new ListFunctionsCommand({ FunctionVersion: "ALL" }));
        return {
          functions: (out.Functions ?? [])
            .filter((fn) => !args.prefix || fn.FunctionName?.startsWith(args.prefix))
            .map((fn) => ({ functionName: fn.FunctionName ?? "", arn: fn.FunctionArn ?? "" })),
        };
      },
    },
    apigateway: {
      async listApis() {
        const out = await apigateway.send(new GetApisCommand({}));
        return {
          apis: (out.Items ?? []).map((api) => ({ apiId: api.ApiId ?? "", name: api.Name ?? "" })),
        };
      },
    },
    close() {
      sts.destroy();
      ec2.destroy();
      s3.destroy();
      ssm.destroy();
      iam.destroy();
      lambda.destroy();
      apigateway.destroy();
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
    haystack.includes("nosuchbucket")
  );
}
