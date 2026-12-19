// Shell helpers.
//
// OpenCode 2's plugin context has no `$` — V1 plugins received Bun's
// shell helper, and V2 plugins own their process API instead. The
// container ships Node 24, so node:child_process is the portable
// choice: it behaves identically under Bun and under Node.

import { execFile } from "node:child_process"
import { promisify } from "node:util"

const execFileAsync = promisify(execFile)

// Bun's `$` escaped interpolations for you. Here it is explicit.
export function quote(value) {
  return `'${String(value).replace(/'/g, `'\\''`)}'`
}

// Run a command with an argument vector — no shell, so nothing needs
// quoting.
export async function run(command, args = [], options = {}) {
  const { stdout, stderr } = await execFileAsync(command, args, {
    encoding: "utf8",
    maxBuffer: 64 * 1024 * 1024,
    ...options,
  })
  return { stdout: stdout ?? "", stderr: stderr ?? "" }
}

// Run a command line through /bin/sh. The caller owns the quoting —
// every interpolated value goes through quote().
export async function sh(command, options = {}) {
  const { stdout, stderr } = await execFileAsync("/bin/sh", ["-c", command], {
    encoding: "utf8",
    maxBuffer: 64 * 1024 * 1024,
    ...options,
  })
  return { stdout: stdout ?? "", stderr: stderr ?? "" }
}
