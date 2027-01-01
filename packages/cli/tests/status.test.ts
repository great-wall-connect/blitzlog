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
      {
        kind: "lambda-function",
        id: "blitzlog-dev-handler",
        name: "blitzlog-dev-handler",
        phase: "core-deploy",
        state: "created",
      },
      {
        kind: "s3-bucket",
        id: "gwc-infra-tf-state",
        name: "gwc-infra-tf-state",
        phase: "bootstrap",
        state: "created",
      },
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

  it("does not call a resource that is only planned a drift", async () => {
    // A plan records the resources it WOULD create. They do not exist
    // yet, and their absence is not drift.
    const record = aRecord({
      resources: [
        {
          kind: "lambda-function",
          id: "blitzlog-dev-handler",
          name: "blitzlog-dev-handler",
          phase: "core-deploy",
          state: "planned",
        },
      ],
    });
    const provider = new FakeProvider();
    const context = makeContext({
      provider,
      store: {
        read: async () => record,
        list: async () => [record],
        write: async () => undefined,
      },
    });

    const envelope = await runStatus(context);

    assert.equal(envelope.blockers.length, 0, "a planned resource is not drift");
    const resource = envelope.installation?.resources[0];
    assert.equal(resource?.state, "planned");
    assert.equal(resource?.present, null);
    assert.ok(
      !provider.calls.some((call) => call.startsWith("resourceExists")),
      "a planned resource is not looked up in the cloud",
    );
  });

  it("checks the cloud in the record's region, not the cli default", async () => {
    const record = aRecord({ region: "eu-west-1" });
    const selections: { region: string; profile?: string }[] = [];
    const provider = new FakeProvider();
    const context = makeContext({
      provider,
      store: {
        read: async () => record,
        list: async () => [record],
        write: async () => undefined,
      },
      options: { region: "ap-east-1" },
    });

    const withSpy: typeof context = {
      ...context,
      createProvider: (selection) => {
        selections.push({ region: selection.region, profile: selection.profile });
        return provider;
      },
    };

    const envelope = await runStatus(withSpy);

    assert.deepEqual(selections, [{ region: "eu-west-1", profile: undefined }]);
    assert.equal(envelope.region, "eu-west-1");
  });

  it("checks the cloud with the RECORDED profile, not the cli one", async () => {
    const record = aRecord({
      options: { ...aRecord().options, profile: "the-recorded-profile" },
    });
    const selections: { profile?: string }[] = [];
    const provider = new FakeProvider();
    const context = makeContext({
      provider,
      store: {
        read: async () => record,
        list: async () => [record],
        write: async () => undefined,
      },
      options: { profile: "the-cli-profile" },
    });

    const withSpy: typeof context = {
      ...context,
      createProvider: (selection) => {
        selections.push({ profile: selection.profile });
        return provider;
      },
    };

    await runStatus(withSpy);

    assert.deepEqual(selections, [{ profile: "the-recorded-profile" }]);
  });

  it("does not report a resource as gone when the credentials are for another account", async () => {
    // A user with named profiles can run status under the ambient
    // profile of a different account. Every resource would look
    // missing, which is a lie: nothing was checked.
    const record = aRecord({ accountId: "123456789012" });
    const provider = new FakeProvider();
    provider.identity = {
      accountId: "999999999999",
      arn: "arn:aws:iam::999999999999:user/other",
      userId: "AIDAOTHERUSERID",
    };
    const context = makeContext({
      provider,
      store: {
        read: async () => record,
        list: async () => [record],
        write: async () => undefined,
      },
    });

    const envelope = await runStatus(context);

    assert.equal(envelope.blockers.length, 0, "an account mismatch is not drift");
    assert.ok(
      envelope.warnings.some((warning) => warning.id === "record.account.mismatch"),
      "the mismatch is reported",
    );
    const missing = envelope.installation?.resources.filter((r) => r.present === false);
    const unchecked = envelope.installation?.resources.filter((r) => r.present === null);
    assert.equal(missing?.length, 0, "nothing is missing; nothing was checked");
    assert.equal(unchecked?.length, 2);
  });

  it("does not report a resource as gone when the credentials cannot be read", async () => {
    const record = aRecord();
    const provider = new FakeProvider();
    provider.identityError = new Error("Could not load credentials");
    const context = makeContext({
      provider,
      store: {
        read: async () => record,
        list: async () => [record],
        write: async () => undefined,
      },
    });

    const envelope = await runStatus(context);

    assert.equal(envelope.blockers.length, 0);
    assert.ok(
      envelope.warnings.some((warning) => warning.id === "record.account.unknown"),
    );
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

  it("does not check the cloud when the record names a provider this cli cannot talk to", async () => {
    const record = aRecord({ provider: "alicloud" });
    const provider = new FakeProvider();
    const context = makeContext({
      provider,
      store: {
        read: async () => record,
        list: async () => [record],
        write: async () => undefined,
      },
    });

    const envelope = await runStatus(context);

    assert.ok(
      envelope.warnings.some((warning) => warning.id === "record.provider.unsupported"),
    );
    assert.ok(!provider.calls.some((call) => call.startsWith("resourceExists")));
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
