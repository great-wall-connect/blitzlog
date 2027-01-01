/**
 * The AWS provider.
 *
 * A read-only view of one AWS account and region. It implements the
 * five provider contracts and nothing more: there is no method here
 * that creates, changes or deletes anything.
 *
 * Every AWS call goes through `read()`, which records the operation.
 * The recording is what lets a test prove the invariant "doctor,
 * `install --plan` and status never invoke a mutating AWS operation" —
 * the test reads the recording and checks it against
 * `READ_ONLY_AWS_OPERATIONS`.
 */

import type { ResourceKind, ResourceReference } from "../../resources.ts";
import {
  classifyProviderError,
  ProviderError,
  type BucketSummary,
  type CallerIdentity,
  type ImageSummary,
  type InstallProvider,
  type ParameterSummary,
  type SubnetSummary,
  type VpcSummary,
} from "../contracts.ts";
import type { AwsOperation, AwsPorts } from "./ports.ts";

/** The image name prefix the release publishes its agent AMIs under. */
export const AGENT_IMAGE_NAME_PREFIX = "blitzlog-agent";

export interface AwsProviderOptions {
  readonly ports: AwsPorts;
  readonly region: string;
}

export class AwsProvider implements InstallProvider {
  readonly name = "aws";

  private readonly ports: AwsPorts;

  private readonly region: string;

  private readonly operations: AwsOperation[] = [];

  constructor(options: AwsProviderOptions) {
    this.ports = options.ports;
    this.region = options.region;
  }

  /**
   * The AWS operations this provider has performed, in order.
   *
   * Exposed for the read-only audit test. It is not part of the
   * provider contract: the engine has no use for it.
   */
  operationsUsed(): readonly AwsOperation[] {
    return [...this.operations];
  }

  getRegion(): string {
    return this.region;
  }

  close(): Promise<void> {
    this.ports.close();
    return Promise.resolve();
  }

  // --- identity -------------------------------------------------------

  async getCallerIdentity(): Promise<CallerIdentity> {
    try {
      const identity = await this.read("sts:GetCallerIdentity", () =>
        this.ports.sts.getCallerIdentity(),
      );
      return identity;
    } catch (error) {
      throw new ProviderError(
        classifyProviderError(error),
        `could not read the caller identity: ${messageOf(error)}`,
        { cause: error },
      );
    }
  }

  /**
   * Whether the region name is one AWS knows about.
   *
   * Used by the preflight to turn "you typed the wrong region" into a
   * blocker instead of a wall of ENI errors later on.
   */
  async isKnownRegion(regionName: string): Promise<boolean> {
    try {
      const result = await this.read("ec2:DescribeRegions", () =>
        this.ports.ec2.describeRegions({ regionNames: [regionName] }),
      );
      return result.regions.some((region) => region.regionName === regionName);
    } catch {
      return false;
    }
  }

  // --- network --------------------------------------------------------

  async listVpcs(): Promise<VpcSummary[]> {
    const result = await this.read("ec2:DescribeVpcs", () =>
      this.ports.ec2.describeVpcs({}),
    );
    return result.vpcs.map((vpc) => ({
      vpcId: vpc.vpcId,
      name: vpc.name,
      isDefault: vpc.isDefault,
      cidrBlock: vpc.cidrBlock,
    }));
  }

  async listSubnets(vpcId: string): Promise<SubnetSummary[]> {
    const [subnets, routeTables] = await Promise.all([
      this.read("ec2:DescribeSubnets", () => this.ports.ec2.describeSubnets({ vpcId })),
      this.read("ec2:DescribeRouteTables", () =>
        this.ports.ec2.describeRouteTables({ vpcId }),
      ),
    ]);

    const mainTable = routeTables.routeTables.find((table) => table.isMain);
    const bySubnet = new Map<string, (typeof routeTables.routeTables)[number]>();
    for (const table of routeTables.routeTables) {
      for (const subnetId of table.subnetIds) {
        bySubnet.set(subnetId, table);
      }
    }

    return subnets.subnets.map((subnet) => {
      const table = bySubnet.get(subnet.subnetId) ?? mainTable;
      const isPublic = table?.hasInternetGateway ?? false;
      return {
        subnetId: subnet.subnetId,
        vpcId: subnet.vpcId,
        availabilityZone: subnet.availabilityZone ?? "",
        cidrBlock: subnet.cidrBlock ?? "",
        isPublic,
        mapPublicIpOnLaunch: subnet.mapPublicIpOnLaunch,
        // The agent is launched without a network interface, so it
        // depends on the subnet for its public address. A route to the
        // gateway is not enough on its own.
        usableForAgent: isPublic && subnet.mapPublicIpOnLaunch,
      };
    });
  }

  // --- secret store ---------------------------------------------------

  async listParameters(prefix: string): Promise<ParameterSummary[]> {
    const result = await this.read("ssm:DescribeParameters", () =>
      this.ports.ssm.describeParameters({ path: prefix }),
    );
    return result.parameters.map((parameter) => ({
      name: parameter.name,
      type: parameter.type,
      lastModified: parameter.lastModified,
    }));
  }

  async describeParameter(name: string): Promise<ParameterSummary | null> {
    const result = await this.read("ssm:DescribeParameters", () =>
      this.ports.ssm.describeParameters({ path: name, exact: true }),
    );
    const found = result.parameters.find((parameter) => parameter.name === name);
    if (!found) {
      return null;
    }
    return {
      name: found.name,
      type: found.type,
      lastModified: found.lastModified,
    };
  }

  // --- object store ---------------------------------------------------

  async describeBucket(name: string): Promise<BucketSummary> {
    try {
      await this.read("s3:HeadBucket", () => this.ports.s3.headBucket({ bucket: name }));
    } catch (error) {
      if (isNotFoundError(error)) {
        return { name, exists: false, accessible: false, versioning: null, encryption: null };
      }
      if (isDeniedError(error)) {
        // The bucket exists but belongs to somebody else. Its
        // configuration is not readable, and it is not usable either.
        return { name, exists: true, accessible: false, versioning: null, encryption: null };
      }
      throw error;
    }

    const [versioning, encryption] = await Promise.all([
      this.read("s3:GetBucketVersioning", () =>
        this.ports.s3.getBucketVersioning({ bucket: name }),
      ),
      this.read("s3:GetBucketEncryption", () =>
        this.ports.s3.getBucketEncryption({ bucket: name }),
      ),
    ]);

    return {
      name,
      exists: true,
      accessible: true,
      versioning: versioning.status,
      encryption: encryption.algorithm,
    };
  }

  // --- images ---------------------------------------------------------

  async findAgentImageCandidate(region: string): Promise<ImageSummary | null> {
    const result = await this.read("ec2:DescribeImages", () =>
      this.ports.ec2.describeImages({ names: [`${AGENT_IMAGE_NAME_PREFIX}-*`] }),
    );
    const candidates = result.images
      .filter((image) => (image.name ?? "").startsWith(AGENT_IMAGE_NAME_PREFIX))
      .sort((a, b) => (b.creationDate ?? "").localeCompare(a.creationDate ?? ""));
    const image = candidates[0];
    if (!image) {
      return null;
    }
    return {
      imageId: image.imageId,
      name: image.name,
      description: image.description,
      architecture: image.architecture,
      region,
      ownerId: image.ownerId,
      creationDate: image.creationDate,
    };
  }

  async describeImage(imageId: string): Promise<ImageSummary | null> {
    const result = await this.read("ec2:DescribeImages", () =>
      this.ports.ec2.describeImages({ imageIds: [imageId] }),
    );
    const image = result.images.find((candidate) => candidate.imageId === imageId);
    if (!image) {
      return null;
    }
    return {
      imageId: image.imageId,
      name: image.name,
      description: image.description,
      architecture: image.architecture,
      region: this.region,
      ownerId: image.ownerId,
      creationDate: image.creationDate,
    };
  }

  // --- resource discovery ---------------------------------------------

  async findResource(kind: ResourceKind, name: string): Promise<ResourceReference | null> {
    switch (kind) {
      case "s3-bucket":
      case "terraform-state":
        return this.findBucket(name, kind);
      case "iam-role":
        return this.findRole(name);
      case "lambda-function":
        return this.findFunction(name);
      case "ec2-image":
        return this.findImage(name);
      case "ec2-security-group":
        return this.findSecurityGroup(name);
      case "ssm-parameter":
        return this.findParameter(name);
      case "api-gateway":
        return this.findApi(name);
      default:
        return null;
    }
  }

  async resourceExists(reference: ResourceReference): Promise<boolean> {
    const found = await this.findResource(reference.kind, reference.name ?? reference.id);
    if (!found) {
      // A resource recorded by id (an image id) is looked up by id.
      if (reference.kind === "ec2-image") {
        const image = await this.describeImage(reference.id);
        return image !== null;
      }
      return false;
    }
    return found.id === reference.id || found.name === reference.name;
  }

  private async findBucket(name: string, kind: ResourceKind): Promise<ResourceReference | null> {
    try {
      await this.read("s3:HeadBucket", () => this.ports.s3.headBucket({ bucket: name }));
      return { kind, id: name, name, phase: "bootstrap", state: "created" };
    } catch (error) {
      if (isNotFoundError(error)) {
        return null;
      }
      // HeadBucket answers 403 for a bucket that exists but belongs to
      // somebody else. The name is taken either way, which is exactly
      // what a collision check needs to know.
      if (isDeniedError(error)) {
        return { kind, id: name, name, phase: "bootstrap", state: "created" };
      }
      throw error;
    }
  }

  private async findRole(name: string): Promise<ResourceReference | null> {
    const role = await this.read("iam:GetRole", () => this.ports.iam.getRole({ roleName: name }));
    if (!role) {
      return null;
    }
    return { kind: "iam-role", id: role.arn, name, phase: "core-deploy", state: "created" };
  }

  private async findFunction(name: string): Promise<ResourceReference | null> {
    const fn = await this.read("lambda:GetFunction", () =>
      this.ports.lambda.getFunction({ functionName: name }),
    );
    if (!fn) {
      return null;
    }
    return { kind: "lambda-function", id: fn.arn, name, phase: "core-deploy", state: "created" };
  }

  private async findImage(name: string): Promise<ResourceReference | null> {
    const result = await this.read("ec2:DescribeImages", () =>
      this.ports.ec2.describeImages({ names: [name] }),
    );
    const image = result.images.find((candidate) => candidate.name === name);
    if (!image) {
      return null;
    }
    return { kind: "ec2-image", id: image.imageId, name, phase: "machine-image", state: "created" };
  }

  private async findSecurityGroup(name: string): Promise<ResourceReference | null> {
    const result = await this.read("ec2:DescribeSecurityGroups", () =>
      this.ports.ec2.describeSecurityGroups({ groupNames: [name] }),
    );
    const group = result.groups.find((candidate) => candidate.groupName === name);
    if (!group) {
      return null;
    }
    return { kind: "ec2-security-group", id: group.groupId, name, phase: "core-deploy", state: "created" };
  }

  private async findParameter(name: string): Promise<ResourceReference | null> {
    const parameter = await this.describeParameter(name);
    if (!parameter) {
      return null;
    }
    return { kind: "ssm-parameter", id: parameter.name, name, phase: "core-deploy", state: "created" };
  }

  private async findApi(name: string): Promise<ResourceReference | null> {
    const result = await this.read("apigateway:ListApis", () => this.ports.apigateway.listApis());
    const api = result.apis.find((candidate) => candidate.name === name);
    if (!api) {
      return null;
    }
    return { kind: "api-gateway", id: api.apiId, name, phase: "core-deploy", state: "created" };
  }

  // --- internals ------------------------------------------------------

  private async read<T>(operation: AwsOperation, call: () => Promise<T>): Promise<T> {
    this.operations.push(operation);
    return call();
  }
}

function messageOf(error: unknown): string {
  return error instanceof Error ? error.message : String(error);
}

function isNotFoundError(error: unknown): boolean {
  return classifyProviderError(error) === "not-found";
}

function isDeniedError(error: unknown): boolean {
  return classifyProviderError(error) === "denied";
}
