/**
 * Argument parsing.
 */

import assert from "node:assert/strict";
import { describe, it } from "node:test";

import { parseArgs } from "../src/cli/args.ts";
import { CliError } from "../src/cli/errors.ts";
import { DEFAULT_REGION, DEFAULT_STATE_BUCKET } from "../src/naming.ts";

describe("argument parsing", () => {
  it("defaults to help when no command is given", () => {
    const args = parseArgs([]);
    assert.equal(args.command, "help");
  });

  it("uses the documented defaults", () => {
    const args = parseArgs(["doctor"]);
    assert.equal(args.provider, "aws");
    assert.equal(args.region, DEFAULT_REGION);
    assert.equal(args.environment, "dev");
    assert.equal(args.stateBucket, DEFAULT_STATE_BUCKET);
    assert.equal(args.json, false);
    assert.equal(args.targetRepository, null);
  });

  it("reads every option", () => {
    const args = parseArgs([
      "install",
      "--plan",
      "--json",
      "--no-record",
      "--region",
      "eu-west-1",
      "--profile",
      "terraform",
      "--environment",
      "prod",
      "--repo",
      "great-wall-connect/blitzlog",
      "--state-bucket",
      "my-state",
      "--agent-logs-bucket",
      "my-logs",
      "--stt-models-bucket",
      "my-models",
      "--vpc-id",
      "vpc-1",
      "--subnet-id",
      "subnet-1",
      "--installation",
      "blz-abc",
    ]);
    assert.equal(args.command, "install");
    assert.equal(args.plan, true);
    assert.equal(args.json, true);
    assert.equal(args.record, false);
    assert.equal(args.region, "eu-west-1");
    assert.equal(args.profile, "terraform");
    assert.equal(args.environment, "prod");
    assert.equal(args.targetRepository, "great-wall-connect/blitzlog");
    assert.equal(args.stateBucket, "my-state");
    assert.equal(args.agentLogsBucket, "my-logs");
    assert.equal(args.sttModelsBucket, "my-models");
    assert.equal(args.vpcId, "vpc-1");
    assert.equal(args.subnetId, "subnet-1");
    assert.equal(args.installation, "blz-abc");
  });

  it("keeps the install record unless the operator opts out", () => {
    assert.equal(parseArgs(["install", "--plan"]).record, true);
    assert.equal(parseArgs(["install", "--plan", "--no-record"]).record, false);
  });

  it("accepts the continue flag the operator handoff uses", () => {
    // The plan hands the operator `install --continue ...`. The flag
    // has to parse, or the handoff command would fail with "unknown
    // option" instead of a clear refusal.
    const args = parseArgs(["install", "--continue", "--installation", "blz-abc"]);
    assert.equal(args.command, "install");
    assert.equal(args.continue, true);
    assert.equal(args.installation, "blz-abc");
  });

  it("rejects an unknown command", () => {
    assert.throws(() => parseArgs(["nonsense"]), CliError);
  });

  it("rejects an unknown provider", () => {
    assert.throws(() => parseArgs(["doctor", "--provider", "gcp"]), /unknown provider/);
  });

  it("rejects an unknown environment", () => {
    assert.throws(() => parseArgs(["doctor", "--environment", "staging"]), /unknown environment/);
  });

  it("rejects a repository that is not owner/name", () => {
    assert.throws(() => parseArgs(["doctor", "--repo", "blitzlog"]), /invalid repository/);
  });

  it("rejects an unknown option", () => {
    assert.throws(() => parseArgs(["doctor", "--nope"]), CliError);
  });

  it("rejects an extra positional argument", () => {
    assert.throws(() => parseArgs(["doctor", "extra"]), /unexpected argument/);
  });

  it("accepts the version flag", () => {
    assert.equal(parseArgs(["--version"]).command, "version");
    assert.equal(parseArgs(["version"]).command, "version");
  });
});
