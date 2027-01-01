/**
 * Secrets never leave.
 *
 * "Secrets never appear in JSON output, logs, the install record, plan
 * files or error messages."
 *
 * The CLI reads an environment full of credentials. These tests put
 * credentials where they could plausibly leak and check that they do
 * not.
 */

import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { join } from "node:path";
import { describe, it } from "node:test";

import { runDoctor } from "../src/commands/doctor.ts";
import { runInstallPlan } from "../src/commands/install.ts";
import { renderHuman } from "../src/protocol/human.ts";
import {
  findSecrets,
  isSecretKey,
  redactDeep,
  redactString,
  REDACTED,
} from "../src/protocol/redact.ts";
import {
  createInstallationRecord,
  type InstallationRecord,
} from "../src/record.ts";
import { FakeProvider, healthyRunner, makeContext, TemporaryRecordStore } from "./fakes.ts";

const AWS_KEY = "AKIAIOSFODNN7EXAMPLE";
const GITHUB_TOKEN = "ghp_0123456789abcdefghijklmnopqrstuvwxyz";
const PEM = "-----BEGIN RSA PRIVATE KEY-----\nMIIEow\n-----END RSA PRIVATE KEY-----";

describe("secret redaction", () => {
  it("redacts an AWS access key id", () => {
    assert.equal(redactString(`the key is ${AWS_KEY} ok`), `the key is ${REDACTED} ok`);
  });

  it("redacts a GitHub token", () => {
    assert.equal(redactString(`token=${GITHUB_TOKEN}`), `token=${REDACTED}`);
  });

  it("redacts a PEM private key block", () => {
    assert.equal(redactString(PEM), REDACTED);
  });

  it("redacts an OpenCode Go key", () => {
    // The value is deliberately low-entropy: it exercises the pattern
    // without putting something that looks like a live key in the
    // repository (the secret scanner reads this file too).
    const key = `oc_sk_${"a".repeat(24)}`;
    assert.equal(redactString(`key=${key}`), "key=[redacted]");
    const hyphenated = `oc_sk-${"b".repeat(24)}`;
    assert.equal(redactString(`key=${hyphenated}`), "key=[redacted]");
  });

  it("redacts a base64 blob but not a git SHA", () => {
    const blob = "QUJDREVGR0hJSktMTU5PUFFSU1RVVldYWVphYmNkZWZnaGlqa2xtbm9wcXJz";
    assert.equal(redactString(blob), REDACTED);
    const sha = "2e399f0c4b6a9d3e1f0a8b7c6d5e4f3a2b1c0d9e8";
    assert.equal(redactString(sha), sha, "a lowercase hex SHA is not a credential");
  });

  it("redacts a value under a secret-looking key", () => {
    const redacted = redactDeep({
      github_app_private_key: "whatever",
      webhookSecret: "whatever",
      opencode_api_key: "whatever",
      region: "ap-east-1",
    });
    assert.equal(redacted.github_app_private_key, REDACTED);
    assert.equal(redacted.webhookSecret, REDACTED);
    assert.equal(redacted.opencode_api_key, REDACTED);
    assert.equal(redacted.region, "ap-east-1");
  });

  it("keeps a boolean under a secret-looking key, so the contract survives", () => {
    const redacted = redactDeep({ requiresSecret: false });
    assert.equal(redacted.requiresSecret, false);
  });

  it("does not redact a reference to a secret by name", () => {
    const redacted = redactDeep({ parameters: ["/blitzlog/dev/github-webhook/secret"] });
    assert.deepEqual(redacted.parameters, ["/blitzlog/dev/github-webhook/secret"]);
  });

  it("knows which key names are secret", () => {
    assert.equal(isSecretKey("github_app_private_key"), true);
    assert.equal(isSecretKey("githubAppPrivateKey"), true);
    assert.equal(isSecretKey("webhook-secret"), true);
    assert.equal(isSecretKey("opencode_api_key"), true);
    assert.equal(isSecretKey("accountId"), false);
    assert.equal(isSecretKey("targetRepository"), false);
  });
});

describe("secrets in the output", () => {
  it("redacts a credential that arrives in an error message", async () => {
    const provider = new FakeProvider();
    provider.identityError = new Error(
      `the request failed with ${AWS_KEY} attached to the profile`,
    );
    const context = makeContext({ provider, runner: healthyRunner() });

    const envelope = await runDoctor(context);
    const serialised = JSON.stringify(envelope);

    assert.ok(!serialised.includes(AWS_KEY), "the credential is not in the JSON output");
    assert.ok(serialised.includes(REDACTED));
  });

  it("keeps a credential out of the readable output", async () => {
    const provider = new FakeProvider();
    provider.identityError = new Error(`failed with ${GITHUB_TOKEN}`);
    const context = makeContext({ provider, runner: healthyRunner() });

    const envelope = await runDoctor(context);
    const rendered = renderHuman(envelope);

    assert.ok(!rendered.includes(GITHUB_TOKEN));
  });

  it("keeps a credential out of the install plan", async () => {
    const provider = new FakeProvider();
    provider.parameters = [
      { name: "/blitzlog/dev/github-webhook/secret", type: "SecureString", lastModified: null },
    ];
    const context = makeContext({ provider, runner: healthyRunner() });

    const envelope = await runInstallPlan(context);
    const serialised = JSON.stringify(envelope);

    assert.ok(!serialised.includes(GITHUB_TOKEN));
    assert.ok(!serialised.includes(PEM));
    assert.ok(!serialised.includes(AWS_KEY));
  });
});

describe("the install record", () => {
  it("refuses to persist a record that holds a credential", async () => {
    const store = await TemporaryRecordStore.create();
    const record = {
      ...createInstallationRecord({
        identity: {
          provider: "aws",
          region: "ap-east-1",
          accountId: "123456789012",
          environment: "dev",
          targetRepository: null,
        },
      }),
      options: { github_app_private_key: "whatever" },
    } as InstallationRecord;

    await assert.rejects(
      () => store.write(record),
      /refusing to write an installation record containing a secret/,
    );

    await store.destroy();
  });

  it("writes a record with no credential in it", async () => {
    const store = await TemporaryRecordStore.create();
    const record = createInstallationRecord({
      identity: {
        provider: "aws",
        region: "ap-east-1",
        accountId: "123456789012",
        environment: "dev",
        targetRepository: "great-wall-connect/blitzlog",
      },
    });

    await store.write(record);

    const raw = await readFile(join(store.directory, `${record.installationId}.json`), "utf8");
    assert.ok(!raw.includes("private_key"));
    assert.ok(!raw.includes("secret"));
    assert.ok(!raw.includes("token"));
    assert.deepEqual(findSecrets(record), []);

    await store.destroy();
  });

  it("keeps the record file readable only by its owner", async () => {
    const store = await TemporaryRecordStore.create();
    const record = createInstallationRecord({
      identity: {
        provider: "aws",
        region: "ap-east-1",
        accountId: "123456789012",
        environment: "dev",
        targetRepository: null,
      },
    });

    await store.write(record);

    const { stat } = await import("node:fs/promises");
    const stats = await stat(join(store.directory, `${record.installationId}.json`));
    assert.equal(stats.mode & 0o777, 0o600);

    await store.destroy();
  });
});
