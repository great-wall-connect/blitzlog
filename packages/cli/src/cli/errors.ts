/**
 * The CLI's exit codes.
 *
 * The distinction between "the command failed" and "the command worked
 * and found a problem" matters to whatever is driving the CLI. A
 * skill (issue #245) reads the JSON document; a shell script reads the
 * exit code. Both need to tell those two cases apart.
 */

/** The command ran and found nothing wrong. */
export const EXIT_OK = 0;

/** The command ran and found a blocker. The output is still valid. */
export const EXIT_BLOCKED = 1;

/** The command could not run: bad arguments, or an unexpected failure. */
export const EXIT_USAGE = 2;

/** An error the CLI can explain to the operator. */
export class CliError extends Error {
  readonly exitCode: number;

  /** What to do about it, when there is something to do. */
  readonly remediation: string | undefined;

  constructor(message: string, options: { exitCode?: number; remediation?: string } = {}) {
    super(message);
    this.name = "CliError";
    this.exitCode = options.exitCode ?? EXIT_USAGE;
    this.remediation = options.remediation;
  }
}
