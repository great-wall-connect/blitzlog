/**
 * The install record.
 */

import assert from "node:assert/strict";
import { describe, it } from "node:test";

import {
  createInstallationRecord,
  installationIdFor,
  parseRecord,
  RECORD_SCHEMA_VERSION,
} from "../src/record.ts";
import { TemporaryRecordStore } from "./fakes.ts";

const IDENTITY = {
  provider: "aws",
  region: "ap-east-1",
  accountId: "123456789012",
  environment: "dev",
  targetRepository: "great-wall-connect/blitzlog",
};

describe("the install record", () => {
  it("derives the same id for the same installation", () => {
    assert.equal(installationIdFor(IDENTITY), installationIdFor({ ...IDENTITY }));
    assert.match(installationIdFor(IDENTITY), /^blz-[0-9a-f]{16}$/);
  });

  it("derives a different id for a different installation", () => {
    const other = installationIdFor({ ...IDENTITY, environment: "prod" });
    assert.notEqual(other, installationIdFor(IDENTITY));
    const otherRepo = installationIdFor({ ...IDENTITY, targetRepository: "other/repo" });
    assert.notEqual(otherRepo, installationIdFor(IDENTITY));
  });

  it("starts with every phase pending", () => {
    const record = createInstallationRecord({ identity: IDENTITY });
    for (const status of Object.values(record.phases)) {
      assert.equal(status, "pending");
    }
    assert.equal(record.schemaVersion, RECORD_SCHEMA_VERSION);
  });

  it("round-trips through the store", async () => {
    const store = await TemporaryRecordStore.create();
    const record = createInstallationRecord({ identity: IDENTITY });

    await store.write(record);
    const read = await store.read(record.installationId);

    assert.ok(read);
    assert.equal(read.installationId, record.installationId);
    assert.equal(read.region, record.region);
    assert.deepEqual(read.phases, record.phases);

    await store.destroy();
  });

  it("lists the records newest first", async () => {
    const store = await TemporaryRecordStore.create();
    const older = createInstallationRecord({
      identity: IDENTITY,
      createdAt: "2026-01-01T00:00:00.000Z",
    });
    const newer = createInstallationRecord({
      identity: { ...IDENTITY, environment: "prod" },
      createdAt: "2026-06-01T00:00:00.000Z",
    });

    await store.write(older);
    await store.write(newer);

    const listed = await store.list();
    assert.deepEqual(
      listed.map((record) => record.installationId),
      [newer.installationId, older.installationId],
    );

    await store.destroy();
  });

  it("refuses to read a record written by a newer version", () => {
    assert.throws(
      () => parseRecord({ schemaVersion: RECORD_SCHEMA_VERSION + 1, installationId: "blz-x" }),
      /unsupported record schema version/,
    );
  });

  it("refuses a record with no installation id", () => {
    assert.throws(() => parseRecord({ schemaVersion: RECORD_SCHEMA_VERSION }), /no installation id/);
  });

  it("refuses an installation id that could escape the record directory", async () => {
    const store = await TemporaryRecordStore.create();
    const record = createInstallationRecord({ identity: IDENTITY });

    await assert.rejects(
      () => store.write({ ...record, installationId: "../../etc/passwd" }),
      /invalid installation id/,
    );

    await store.destroy();
  });

  it("reports no record for an installation that does not exist", async () => {
    const store = await TemporaryRecordStore.create();
    assert.equal(await store.read("blz-doesnotexist"), null);
    await store.destroy();
  });
});
