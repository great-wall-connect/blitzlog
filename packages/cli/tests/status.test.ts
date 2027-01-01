/**
 * `blitzlog status`.
 */

import assert from "node:assert/strict";
import { describe, it } from "node:test";

import { runStatus } from "../src/commands/status.ts";
import {
  createInstallationRecord,
  type InstallationRecord,
} from "../src/record.ts";
import { FakeProvider, makeContext } from "./fakes.ts";

function aRecord(overrides: Partial<InstallationRecord> = {}): InstallationRecord {
  const base = createInstallationRecord({
    identity: {
      provider: "aws",
      region: "ap-east-1",
      accountId: "123456789012",
      environment: "dev",
      targetRepository: "great-wall-connect/blitzlog",
    },
    resources: [
      { kind: "lambda-function", id: "blitzlog-dev-handler", name: "blitzlog-dev-handler", phase: "core-deploy" },
      { kind: "s3-bucket", id: "gwc-infra-tf-state", name: "gwc-infra-tf-state", phase: "bootstrap" },
    ],
  });
  return { ...base, ...overrides };
}

describe("status", () => {
  it("reports that nothing is installed when there is no record", async () => {
    const context = makeContext({ provider: new FakeProvider() });

    const envelope = await runStatus(context);

    assert.equal(envelope.state, "not-installed");
    assert.equal(envelope.actions[0]?.command, "blitzlog install --plan");
  });

  it("reports the phases of a recorded installation", async () => {
    const record = aRecord({
      phases: { ...aRecord().phases, preflight: "complete", bootstrap: "complete" },
    });
    const context = makeContext({
      provider: new FakeProvider(),
      store: {
        read: async () => record,
        list: async () => [record],
        write: async () => undefined,
      },
    });

    const envelope = await runStatus(context);

    assert.equal(envelope.state, "in-progress");
    assert.equal(envelope.installation?.phases.preflight, "complete");
    assert.equal(envelope.installation?.installationId, record.installationId);
  });

  it("reports an installation whose phases are all complete as complete", async () => {
    const phases = Object.fromEntries(
      Object.keys(aRecord().phases).map((phase) => [phase, "complete"]),
    ) as InstallationRecord["phases"];
    const record = aRecord({ phases });
    const context = makeContext({
      provider: new FakeProvider(),
      store: {
        read: async () => record,
        list: async () => [record],
        write: async () => undefined,
      },
    });

    const envelope = await runStatus(context);

    assert.equal(envelope.state, "complete");
  });

  it("detects that a recorded resource is gone", async () => {
    const record = aRecord();
    const provider = new FakeProvider();
    provider.addResource("lambda-function", "blitzlog-dev-handler");
    // The state bucket is deliberately absent.
    const context = makeContext({
      provider,
      store: {
        read: async () => record,
        list: async () => [record],
        write: async () => undefined,
      },
    });

    const envelope = await runStatus(context);

    assert.ok(envelope.blockers.some((blocker) => blocker.id === "record.resources.drift"));
    const missing = envelope.installation?.resources.filter((r) => r.present === false);
    assert.equal(missing?.length, 1);
    assert.equal(missing?.[0]?.id, "gwc-infra-tf-state");
  });

  it("says a resource is unchecked, not missing, when the cloud cannot be reached", async () => {
    const record = aRecord();
    const provider = new FakeProvider();
    provider.cloudError = new Error("network is unreachable");
    const context = makeContext({
      provider,
      store: {
        read: async () => record,
        list: async () => [record],
        write: async () => undefined,
      },
    });

    const envelope = await runStatus(context);

    const missing = envelope.installation?.resources.filter((r) => r.present === false);
    const unchecked = envelope.installation?.resources.filter((r) => r.present === null);
    assert.equal(missing?.length, 0, "an unreachable cloud is not a missing resource");
    assert.equal(unchecked?.length, 2);
    assert.ok(envelope.warnings.some((warning) => warning.id === "record.resources.unreachable"));
  });

  it("finds the installation by id when one is named", async () => {
    const record = aRecord();
    const requested: string[] = [];
    const context = makeContext({
      provider: new FakeProvider(),
      store: {
        read: async (id) => {
          requested.push(id);
          return record;
        },
        list: async () => [record],
        write: async () => undefined,
      },
    });

    await runStatus(context, "blz-abc123");

    assert.deepEqual(requested, ["blz-abc123"]);
  });
});
