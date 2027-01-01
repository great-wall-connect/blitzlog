/**
 * Secret redaction.
 *
 * The CLI reads an environment that is full of credentials — a GitHub
 * App private key, a webhook HMAC secret, an inference API key. None of
 * them may reach a JSON document, a log line, an error message, the
 * install record or a plan file.
 *
 * Two independent rules catch them:
 *
 *   1. A KEY whose NAME looks like a credential (`github_app_private_key`,
 *      `webhook_secret`, `opencode_api_key`) is always redacted, whatever
 *      its value. This is the rule that matters, because the CLI knows
 *      which names are secret even when the value is an opaque blob.
 *
 *   2. A VALUE that matches a known credential FORMAT (an AWS access key
 *      id, a GitHub token, a PEM block, a JWT) is redacted wherever it
 *      appears, including inside a longer string. This is the safety net
 *      for a credential that arrives in a field nobody thought of.
 *
 * The rules are deliberately asymmetric: they over-redact rather than
 * under-redact. A redacted field that was harmless costs a little
 * context; a leaked credential costs the operator a rotation.
 */

/** The placeholder that replaces a redacted value. */
export const REDACTED = "[redacted]";

/**
 * Key names whose VALUES are credentials.
 *
 * Matched case-insensitively against the key, allowing separators, so
 * `github_app_private_key`, `githubAppPrivateKey` and `private-key` all
 * match.
 */
const SECRET_KEY_PATTERN =
  /(secret|password|passwd|token|private[-_ ]?key|api[-_ ]?key|credential|authorization)/i;

/**
 * Value formats that are credentials wherever they appear.
 *
 * The base64 rule is deliberately narrow: it requires an uppercase
 * letter AND a digit over a long run, which excludes the lowercase-hex
 * strings that show up constantly in this codebase (git SHAs, AMI ids,
 * account ids) and would otherwise redact half the plan.
 */
const SECRET_VALUE_PATTERNS: readonly RegExp[] = [
  // AWS access key id (long-lived AKIA, session ASIA).
  /\b(?:AKIA|ASIA)[0-9A-Z]{16}\b/g,
  // GitHub personal access / OAuth / app tokens.
  /\b(?:gh[pousr]_[A-Za-z0-9]{16,}|github_pat_[A-Za-z0-9_]{20,})\b/g,
  // A PEM private key block, raw or with the newlines escaped.
  /-----BEGIN [A-Z ]*PRIVATE KEY-----(?:\\n|[\s\S])*?-----END [A-Z ]*PRIVATE KEY-----/g,
  // A JSON web token.
  /\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b/g,
  // A Slack token.
  /\bxox[baprs]-[A-Za-z0-9-]{10,}\b/g,
  // An inference provider key ("sk-cp-..." and friends).
  /\bsk-[A-Za-z0-9_-]{16,}\b/g,
  // An OpenCode Go key ("oc_sk_..." and "oc_sk-...").
  /\boc_sk[_-][A-Za-z0-9_-]{16,}\b/g,
  // A long base64 blob: an uppercase letter AND a digit, no separators.
  /(?=[A-Za-z0-9+/]*[A-Z])(?=[A-Za-z0-9+/]*[0-9])[A-Za-z0-9+/]{32,}={0,2}/g,
];

/** Whether a key NAME denotes a credential. */
export function isSecretKey(key: string): boolean {
  return SECRET_KEY_PATTERN.test(key);
}

/**
 * Replace every credential-shaped substring in a string.
 *
 * The string is returned unchanged when nothing matches, so the common
 * case allocates nothing.
 */
export function redactString(input: string): string {
  let out = input;
  for (const pattern of SECRET_VALUE_PATTERNS) {
    // The patterns are global, so each one keeps its own lastIndex.
    pattern.lastIndex = 0;
    out = out.replace(pattern, REDACTED);
  }
  return out;
}

function isPlainObject(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

/**
 * Recursively redact a JSON-shaped value.
 *
 * Object KEYS are preserved — a caller reading the document still knows
 * that a `github_webhook_secret` field was present — but the value
 * under a secret-looking key is replaced wholesale.
 *
 * A BOOLEAN is never redacted, whatever its key. `requiresSecret:
 * false` is the field that PROVES an action needs no credential, and
 * replacing it with "[redacted]" would destroy the very guarantee it
 * states. A boolean cannot be a credential.
 */
export function redactDeep<T>(value: T): T {
  if (typeof value === "string") {
    return redactString(value) as unknown as T;
  }
  if (Array.isArray(value)) {
    return (value as unknown[]).map((item) => redactDeep(item)) as unknown as T;
  }
  if (isPlainObject(value)) {
    const out: Record<string, unknown> = {};
    for (const [key, item] of Object.entries(value)) {
      out[key] = isSecretKey(key) && typeof item !== "boolean" ? REDACTED : redactDeep(item);
    }
    return out as unknown as T;
  }
  return value;
}

/** A place in a document where something credential-shaped was found. */
export interface SecretFinding {
  /** Dotted path to the offending value, e.g. `phases.preflight.note`. */
  readonly path: string;
  /** Why it was flagged: the key name or the value format. */
  readonly reason: "secret-key" | "secret-value";
}

/**
 * Find every credential-shaped value in a document.
 *
 * Used by the install-record writer, which REFUSES to persist a record
 * that contains one: a record that holds a secret is a bug, and the
 * right response to a bug is to fail loudly rather than to write the
 * file and hope the redaction catches it later.
 */
export function findSecrets(value: unknown, path = ""): SecretFinding[] {
  const findings: SecretFinding[] = [];
  walk(value, path, findings);
  return findings;
}

function walk(value: unknown, path: string, findings: SecretFinding[]): void {
  if (typeof value === "string") {
    for (const pattern of SECRET_VALUE_PATTERNS) {
      pattern.lastIndex = 0;
      if (pattern.test(value)) {
        findings.push({ path, reason: "secret-value" });
        return;
      }
    }
    return;
  }
  if (Array.isArray(value)) {
    value.forEach((item, index) => walk(item, `${path}[${index}]`, findings));
    return;
  }
  if (isPlainObject(value)) {
    for (const [key, item] of Object.entries(value)) {
      const childPath = path ? `${path}.${key}` : key;
      // A boolean is not a credential, so `requiresSecret: false` is
      // not a finding. A number under a secret-ish key still is.
      if (isSecretKey(key) && typeof item !== "boolean") {
        findings.push({ path: childPath, reason: "secret-key" });
        continue;
      }
      walk(item, childPath, findings);
    }
  }
}
