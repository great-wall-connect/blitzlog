/**
 * The phase model.
 *
 * The phase names and the state transitions are a contract with the
 * install record on disk and with the later issues that execute the
 * phases. A change here invalidates every record ever written, so the
 * transitions are tested as rules rather than as behaviour.
 */

import assert from "node:assert/strict";
import { describe, it } from "node:test";

import {
  canTransition,
  isPhaseId,
  isPhaseStatus,
  MUTATING_PHASES,
  PHASE_IDS,
  PHASE_METADATA,
  PHASE_STATUSES,
  PHASE_TRANSITIONS,
} from "../src/phases.ts";

describe("the phase model", () => {
  it("names the phases of an installation, in order", () => {
    assert.deepEqual([...PHASE_IDS], [
      "preflight",
      "github-connection",
      "inference-policy",
      "owner-enrolment",
      "bootstrap",
      "machine-image",
      "core-deploy",
      "webhook-connection",
      "verification",
    ]);
  });

  it("gives every phase a title and a summary", () => {
    for (const phase of PHASE_IDS) {
      const metadata = PHASE_METADATA[phase];
      assert.ok(metadata.title.length > 0, `${phase} has a title`);
      assert.ok(metadata.summary.length > 0, `${phase} has a summary`);
    }
  });

  it("marks only the read-only phases as non-mutating", () => {
    assert.deepEqual([...MUTATING_PHASES], [
      "github-connection",
      "inference-policy",
      "owner-enrolment",
      "bootstrap",
      "machine-image",
      "core-deploy",
      "webhook-connection",
    ]);
  });

  it("allows a phase to start, finish, be skipped and be retried", () => {
    assert.equal(canTransition("pending", "in-progress"), true);
    assert.equal(canTransition("in-progress", "complete"), true);
    assert.equal(canTransition("pending", "skipped"), true);
    assert.equal(canTransition("blocked", "pending"), true);
    assert.equal(canTransition("failed", "pending"), true);
  });

  it("does not allow a completed phase to change", () => {
    assert.equal(canTransition("complete", "in-progress"), false);
    assert.equal(canTransition("complete", "pending"), false);
    assert.equal(canTransition("complete", "failed"), false);
  });

  it("does not allow a phase to skip straight to complete", () => {
    assert.equal(canTransition("pending", "complete"), false);
  });

  it("gives every status a transition list", () => {
    for (const status of PHASE_STATUSES) {
      assert.ok(Array.isArray(PHASE_TRANSITIONS[status]), `${status} has transitions`);
    }
  });

  it("recognises its own identifiers", () => {
    assert.equal(isPhaseId("preflight"), true);
    assert.equal(isPhaseId("not-a-phase"), false);
    assert.equal(isPhaseStatus("complete"), true);
    assert.equal(isPhaseStatus("done"), false);
  });
});
