/**
 * The test doubles.
 *
 * The suite runs with no cloud account, no network and no AWS
 * credentials. Everything the CLI touches — the cloud, the local
 * tools, the filesystem — is faked here.
 *
 * The fakes RECORD what they were asked to do. That is what lets the
 * read-only test assert the invariant from the other side: it does not
 * trust the provider to be honest about its own calls, it checks the
 * recording.
 */

import { mkdtemp, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";

import type { CommandContext, GlobalOptions } from "../src/commands/context.ts";
import type {
  BucketSummary,
  CallerIdentity,
  ImageSummary,
  InstallProvider,
  ParameterSummary,
  SubnetSummary,
  VpcSummary,
} from "../src/providers/contracts.ts";
import type { ResourceKind, ResourceReference } from "../src/resources.ts";
import { FileRecordStore, type RecordStore } from "../src/record.ts";
import type { CommandOptions, CommandResult, CommandRunner } from "../src/runners/command.ts";

/** A provider whose answers the test decides. */
export class FakeProvider implements InstallProvider {
  readonly name = "aws";

  /** The methods the CLI called, in order. */
  readonly calls: string[] = [];

  identity: CallerIdentity | null = {
    accountId: "123456789012",
    arn: "arn:aws:iam::123456789012:user/operator",
    userId: "AIDAEXAMPLEUSERID",
  };

  /** Thrown by `getCallerIdentity` when set. */
  identityError: Error | null = null;

  region = "ap-east-1";

  knownRegions: string[] = ["ap-east-1", "us-east-1", "eu-west-1"];

  vpcs: VpcSummary[] = [
    { vpcId: "vpc-0123456789abcdef0", name: "default", isDefault: true, cidrBlock: "10.0.0.0/16" },
  ];

  subnets: SubnetSummary[] = [
    {
      subnetId: "subnet-0123456789abcdef0",
      vpcId: "vpc-0123456789abcdef0",
      availabilityZone: "ap-east-1a",
      cidrBlock: "10.0.1.0/24",
      isPublic: true,
      mapPublicIpOnLaunch: true,
    },
  ];

  parameters: ParameterSummary[] = [];

  buckets: Record<string, BucketSummary> = {};

  images: ImageSummary[] = [];

  /** Existing resources, keyed by `${kind}:${name}`. */
  resources = new Map<string, ResourceReference>();

  /** Thrown by every call when set, to simulate an unreachable cloud. */
  cloudError: Error | null = null;

  async getCallerIdentity(): Promise<CallerIdentity> {
    this.calls.push("getCallerIdentity");
    if (this.identityError) {
      throw this.identityError;
    }
    if (!this.identity) {
      throw new Error("no credentials");
    }
    return this.identity;
  }

  getRegion(): string {
    return this.region;
  }

  async isKnownRegion(region: string): Promise<boolean> {
    this.calls.push("isKnownRegion");
    return this.knownRegions.includes(region);
  }

  async listVpcs(): Promise<VpcSummary[]> {
    this.calls.push("listVpcs");
    this.throwIfCloudBroken();
    return this.vpcs;
  }

  async listSubnets(vpcId: string): Promise<SubnetSummary[]> {
    this.calls.push("listSubnets");
    this.throwIfCloudBroken();
    return this.subnets.filter((subnet) => subnet.vpcId === vpcId);
  }

  async listParameters(prefix: string): Promise<ParameterSummary[]> {
    this.calls.push("listParameters");
    this.throwIfCloudBroken();
    return this.parameters.filter((parameter) => parameter.name.startsWith(prefix));
  }

  async describeParameter(name: string): Promise<ParameterSummary | null> {
    this.calls.push("describeParameter");
    this.throwIfCloudBroken();
    return this.parameters.find((parameter) => parameter.name === name) ?? null;
  }

  async describeBucket(name: string): Promise<BucketSummary> {
    this.calls.push("describeBucket");
    this.throwIfCloudBroken();
    return (
      this.buckets[name] ?? { name, exists: false, versioning: null, encryption: null }
    );
  }

  async resolveAgentImage(region: string): Promise<ImageSummary | null> {
    this.calls.push("resolveAgentImage");
    this.throwIfCloudBroken();
    return this.images.find((image) => image.region === region) ?? null;
  }

  async describeImage(imageId: string): Promise<ImageSummary | null> {
    this.calls.push("describeImage");
    this.throwIfCloudBroken();
    return this.images.find((image) => image.imageId === imageId) ?? null;
  }

  async findResource(kind: ResourceKind, name: string): Promise<ResourceReference | null> {
    this.calls.push(`findResource:${kind}`);
    this.throwIfCloudBroken();
    return this.resources.get(`${kind}:${name}`) ?? null;
  }

  async resourceExists(reference: ResourceReference): Promise<boolean> {
    this.calls.push(`resourceExists:${reference.kind}`);
    this.throwIfCloudBroken();
    return this.resources.has(`${reference.kind}:${reference.name ?? reference.id}`);
  }

  /** Make a resource exist, so a collision check finds it. */
  addResource(kind: ResourceKind, name: string, id = `${kind}-${name}`): void {
    this.resources.set(`${kind}:${name}`, { kind, id, name, phase: "core-deploy" });
  }

  private throwIfCloudBroken(): void {
    if (this.cloudError) {
      throw this.cloudError;
    }
  }
}

/** A command runner that records every invocation. */
export class FakeCommandRunner implements CommandRunner {
  readonly calls: { command: string; args: string[] }[] = [];

  /** Answers keyed by `"<command> <arg>"`. */
  readonly responses = new Map<string, CommandResult>();

  constructor(answers: Record<string, Partial<CommandResult>> = {}) {
    for (const [key, answer] of Object.entries(answers)) {
      this.responses.set(key, {
        command: key.split(" ")[0] ?? key,
        args: key.split(" ").slice(1),
        code: answer.code ?? 0,
        stdout: answer.stdout ?? "",
        stderr: answer.stderr ?? "",
      });
    }
  }

  async run(
    command: string,
    args: readonly string[],
    _options: CommandOptions = {},
  ): Promise<CommandResult> {
    this.calls.push({ command, args: [...args] });
    const key = `${command} ${args.join(" ")}`.trim();
    const answer = this.responses.get(key);
    if (answer) {
      return { ...answer, command, args: [...args] };
    }
    return { command, args: [...args], code: 127, stdout: "", stderr: "not found" };
  }

  /** Every command that was run, as a single string. */
  commands(): string[] {
    return this.calls.map((call) => `${call.command} ${call.args.join(" ")}`.trim());
  }
}

/** The options a test uses by default. */
export function defaultOptions(overrides: Partial<GlobalOptions> = {}): GlobalOptions {
  return {
    provider: "aws",
    region: "ap-east-1",
    profile: undefined,
    environment: "dev",
    targetRepository: "great-wall-connect/blitzlog",
    stateBucket: "gwc-infra-tf-state",
    vpcId: undefined,
    subnetId: undefined,
    record: false,
    ...overrides,
  };
}

/** A record store backed by a temporary directory. */
export class TemporaryRecordStore implements RecordStore {
  readonly directory: string;

  private readonly store: FileRecordStore;

  constructor(directory: string) {
    this.directory = directory;
    this.store = new FileRecordStore(directory);
  }

  static async create(): Promise<TemporaryRecordStore> {
    const directory = await mkdtemp(join(tmpdir(), "blitzlog-cli-test-"));
    return new TemporaryRecordStore(directory);
  }

  read(installationId: string) {
    return this.store.read(installationId);
  }

  list() {
    return this.store.list();
  }

  write(record: Parameters<FileRecordStore["write"]>[0]) {
    return this.store.write(record);
  }

  async destroy(): Promise<void> {
    await rm(this.directory, { recursive: true, force: true });
  }
}

/** Build a context around the fakes. */
export function makeContext(options: {
  provider?: FakeProvider;
  runner?: FakeCommandRunner;
  store?: RecordStore;
  options?: Partial<GlobalOptions>;
}): CommandContext {
  return {
    provider: options.provider ?? new FakeProvider(),
    runner: options.runner ?? new FakeCommandRunner({ "terraform version": { code: 0, stdout: "Terraform v1.9.5\n" } }),
    store: options.store ?? new FileRecordStore("/nonexistent-blitzlog-test-dir"),
    options: defaultOptions(options.options),
  };
}

/** A runner whose Terraform and git both answer. */
export function healthyRunner(): FakeCommandRunner {
  return new FakeCommandRunner({
    "terraform version": { code: 0, stdout: "Terraform v1.9.5\non linux_amd64\n" },
    "git --version": { code: 0, stdout: "git version 2.43.0\n" },
  });
}
