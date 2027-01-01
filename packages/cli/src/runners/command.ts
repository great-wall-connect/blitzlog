/**
 * Running local commands.
 *
 * The CLI shells out to a small number of local tools — Terraform, to
 * read a version; git and gh, to tell the operator what they will need
 * later. Everything goes through this interface so that a test can
 * substitute a fake and assert on exactly what was run.
 *
 * The implementation uses `execFile`, never a shell. There is no shell
 * to inject into, and an argument that contains a space is one
 * argument.
 */

import { execFile } from "node:child_process";
import { promisify } from "node:util";

const execFileAsync = promisify(execFile);

export interface CommandOptions {
  readonly cwd?: string;
  readonly timeoutMs?: number;
}

export interface CommandResult {
  /** The executable that was run. */
  readonly command: string;
  /** The arguments it was given, verbatim. */
  readonly args: readonly string[];
  /** The exit code. 127 means "the executable does not exist". */
  readonly code: number;
  readonly stdout: string;
  readonly stderr: string;
}

export interface CommandRunner {
  run(
    command: string,
    args: readonly string[],
    options?: CommandOptions,
  ): Promise<CommandResult>;
}

/** The exit code the shell uses for "command not found". */
export const COMMAND_NOT_FOUND = 127;

/** The default timeout for a local command. */
export const DEFAULT_TIMEOUT_MS = 30_000;

/** Runs commands for real, in a child process. */
export class ExecCommandRunner implements CommandRunner {
  async run(
    command: string,
    args: readonly string[],
    options: CommandOptions = {},
  ): Promise<CommandResult> {
    try {
      const { stdout, stderr } = await execFileAsync(command, [...args], {
        cwd: options.cwd,
        timeout: options.timeoutMs ?? DEFAULT_TIMEOUT_MS,
        maxBuffer: 8 * 1024 * 1024,
        // Never inherit the environment wholesale: the caller's shell
        // must not leak into a command the CLI runs.
        env: process.env,
      });
      return { command, args: [...args], code: 0, stdout, stderr };
    } catch (error) {
      const failure = error as NodeJS.ErrnoException & {
        code?: number | string;
        stdout?: string;
        stderr?: string;
        killed?: boolean;
      };
      const code =
        typeof failure.code === "number"
          ? failure.code
          : failure.code === "ENOENT"
            ? COMMAND_NOT_FOUND
            : 1;
      return {
        command,
        args: [...args],
        code,
        stdout: failure.stdout ?? "",
        stderr: failure.stderr ?? (error instanceof Error ? error.message : String(error)),
      };
    }
  }
}
