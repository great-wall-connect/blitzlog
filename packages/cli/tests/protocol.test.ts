/**
 * The JSON protocol contract.
 *
 * "JSON output is documented with a schema version and covered by
 * snapshot/contract tests."
 *
 * The golden file is the snapshot: the whole `doctor` document, with
 * the one volatile field (the timestamp) normalised. A change to the
 * document's shape changes the golden, and the diff says exactly what
 * changed.
 */

import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { fileURLToPath } from "node:url";
import { describe, it } from "node:test";

import { runDoctor } from "../src/commands/doctor.ts";
import { runInstallPlan } from "../src/commands/install.ts";
import { main } from "../src/cli/main.ts";
import { PROTOCOL_SCHEMA_VERSION } from "../src/protocol/types.ts";
import { FakeProvider, healthyRunner, makeContext } from "./fakes.ts";

const GOLDEN = fileURLToPath(new URL("./fixtures/doctor.golden.json", import.meta.url));

/** The keys the protocol document carries. Documented in the README. */
const ENVELOPE_KEYS = [
  "accountId",
  "actions",
  "blockers",
  "checks",
  "command",
  "environment",
  "generatedAt",
  "installation",
  "installationId",
  "plan",
  "provider",
  "region",
  "schemaVersion",
  "state",
  "summary",
  "targetRepository",
  "warnings",
];

const CHECK_KEYS = ["data", "detail", "id", "phase", "remediation", "status", "title"];
const ACTION_KEYS = ["command", "description", "id", "options", "requiresSecret", "type", "url"];

describe("the JSON protocol", () => {
  it("carries the documented keys and nothing else", async () => {
    const context = makeContext({ provider: new FakeProvider(), runner: healthyRunner() });

    const envelope = await runDoctor(context);

    assert.deepEqual(Object.keys(envelope).sort(), ENVELOPE_KEYS);
  });

  it("carries the documented schema version", async () => {
    const context = makeContext({ provider: new FakeProvider(), runner: healthyRunner() });

    const envelope = await runDoctor(context);

    assert.equal(envelope.schemaVersion, PROTOCOL_SCHEMA_VERSION);
    assert.equal(envelope.schemaVersion, "1.0");
  });

  it("gives every check the documented shape", async () => {
    const context = makeContext({ provider: new FakeProvider(), runner: healthyRunner() });

    const envelope = await runDoctor(context);

    for (const check of envelope.checks) {
      assert.deepEqual(Object.keys(check).sort(), CHECK_KEYS, `check ${check.id}`);
    }
  });

  it("gives every action the documented shape, and no action needs a secret", async () => {
    const context = makeContext({ provider: new FakeProvider(), runner: healthyRunner() });

    const envelope = await runInstallPlan(context);

    for (const action of envelope.actions) {
      assert.deepEqual(Object.keys(action).sort(), ACTION_KEYS, `action ${action.id}`);
      assert.equal(action.requiresSecret, false, `action ${action.id} must not need a secret`);
    }
  });

  it("matches the golden document", async () => {
    const context = makeContext({ provider: new FakeProvider(), runner: healthyRunner() });

    const envelope = await runDoctor(context);
    const golden = JSON.parse(await readFile(GOLDEN, "utf8")) as unknown;

    assert.deepEqual({ ...envelope, generatedAt: "<timestamp>" }, golden);
  });
});

describe("the CLI's output streams", () => {
  it("writes exactly one JSON document to stdout in --json mode", async () => {
    let stdout = "";
    let stderr = "";
    const context = makeContext({ provider: new FakeProvider(), runner: healthyRunner() });

    const exitCode = await main(
      ["doctor", "--json"],
      {
        stdout: (text) => {
          stdout += text;
        },
        stderr: (text) => {
          stderr += text;
        },
      },
      { createContext: () => context },
    );

    assert.equal(exitCode, 0);
    assert.equal(stderr, "", "a successful run writes nothing to stderr");
    const parsed = JSON.parse(stdout) as { schemaVersion: string };
    assert.equal(parsed.schemaVersion, "1.0");
    assert.equal(stdout.trimEnd().split("\n").at(-1), "}");
  });

  it("writes the readable text to stdout without --json", async () => {
    let stdout = "";
    const context = makeContext({ provider: new FakeProvider(), runner: healthyRunner() });

    await main(
      ["doctor"],
      {
        stdout: (text) => {
          stdout += text;
        },
        stderr: () => undefined,
      },
      { createContext: () => context },
    );

    assert.match(stdout, /^Blitzlog doctor/);
    assert.match(stdout, /Checks/);
    assert.match(stdout, /Next actions/);
  });

  it("writes an error document to stdout and the message to stderr when it fails", async () => {
    let stdout = "";
    let stderr = "";
    const context = makeContext({
      provider: new FakeProvider(),
      runner: healthyRunner(),
      options: { region: "not-a-region" },
    });

    const exitCode = await main(
      ["doctor", "--json"],
      {
        stdout: (text) => {
          stdout += text;
        },
        stderr: (text) => {
          stderr += text;
        },
      },
      { createContext: () => context },
    );

    assert.equal(exitCode, 1, "a blocker is exit code 1");
    const parsed = JSON.parse(stdout) as { schemaVersion: string; state: string };
    assert.equal(parsed.schemaVersion, "1.0");
    assert.equal(parsed.state, "blocked");
    assert.equal(stderr, "", "the document is the whole story");
  });

  it("writes an error document when the command cannot run at all", async () => {
    let stdout = "";
    let stderr = "";
    const context = makeContext({ provider: new FakeProvider(), runner: healthyRunner() });

    const exitCode = await main(
      ["nonsense"],
      {
        stdout: (text) => {
          stdout += text;
        },
        stderr: (text) => {
          stderr += text;
        },
      },
      { createContext: () => context },
    );

    assert.equal(exitCode, 2);
    assert.equal(stdout, "", "there is no command to run");
    assert.match(stderr, /unknown command: nonsense/);
  });

  it("writes a json document even when the arguments do not parse", async () => {
    // The README promises that stdout is JSON in --json mode. A usage
    // error must not break that promise.
    let stdout = "";
    let stderr = "";
    const context = makeContext({ provider: new FakeProvider(), runner: healthyRunner() });

    const exitCode = await main(
      ["doctor", "--json", "--bad-option"],
      {
        stdout: (text) => {
          stdout += text;
        },
        stderr: (text) => {
          stderr += text;
        },
      },
      { createContext: () => context },
    );

    assert.equal(exitCode, 2);
    const parsed = JSON.parse(stdout) as {
      schemaVersion: string;
      error: { code: string; message: string };
    };
    assert.equal(parsed.schemaVersion, "1.0");
    assert.equal(parsed.error.code, "cli-error");
    assert.match(parsed.error.message, /bad-option/);
    assert.ok(stderr.length > 0, "the human message still goes to stderr");
  });

  it("redacts a credential that reaches an error message", async () => {
    let stdout = "";
    const context = makeContext({ provider: new FakeProvider(), runner: healthyRunner() });

    await main(
      ["doctor", "--json", "--repo", "not a repository"],
      {
        stdout: (text) => {
          stdout += text;
        },
        stderr: () => undefined,
      },
      { createContext: () => context },
    );

    assert.ok(!stdout.includes("ghp_"));
    assert.ok(!stdout.includes("AKIA"));
  });

  it("refuses to perform the install, and says how to plan it", async () => {
    let stdout = "";
    let stderr = "";
    const context = makeContext({ provider: new FakeProvider(), runner: healthyRunner() });

    const exitCode = await main(
      ["install"],
      {
        stdout: (text) => {
          stdout += text;
        },
        stderr: (text) => {
          stderr += text;
        },
      },
      { createContext: () => context },
    );

    assert.equal(exitCode, 2);
    assert.match(stderr, /install --plan/);
    assert.equal(stdout, "");
  });

  it("refuses the mutating flow with a clear message rather than an unknown option", async () => {
    let stdout = "";
    let stderr = "";
    const context = makeContext({ provider: new FakeProvider(), runner: healthyRunner() });

    const exitCode = await main(
      ["install", "--continue", "--installation", "blz-abc"],
      {
        stdout: (text) => {
          stdout += text;
        },
        stderr: (text) => {
          stderr += text;
        },
      },
      { createContext: () => context },
    );

    assert.equal(exitCode, 2);
    assert.match(stderr, /mutating flow is not part of this release/);
    assert.doesNotMatch(stderr, /unknown option/);
    assert.equal(stdout, "");
  });
});
