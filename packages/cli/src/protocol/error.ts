/**
 * The error document.
 *
 * When a command cannot run at all — bad arguments, an unreadable
 * record — the CLI still writes valid JSON to stdout in `--json` mode.
 * A consumer that parses stdout must never be handed a half-written
 * document or an empty string it has to guess about.
 *
 * The document has the same `schemaVersion` as a successful one, so a
 * consumer can tell the two apart without a separate handshake.
 */

import { PROTOCOL_SCHEMA_VERSION } from "./types.ts";

export interface ErrorDocument {
  readonly schemaVersion: string;
  readonly error: {
    /** A stable, machine-readable code. */
    readonly code: string;
    readonly message: string;
    /** What to do about it, when there is something to do. */
    readonly remediation: string | null;
  };
}

export function buildErrorDocument(
  code: string,
  message: string,
  remediation?: string,
): ErrorDocument {
  return {
    schemaVersion: PROTOCOL_SCHEMA_VERSION,
    error: {
      code,
      message,
      remediation: remediation ?? null,
    },
  };
}
