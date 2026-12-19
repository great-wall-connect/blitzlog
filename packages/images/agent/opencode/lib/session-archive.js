import { mkdir, writeFile } from "node:fs/promises"
import { run, sh, quote } from "./shell.js"

export async function archiveSession({ archiveDir = "/workspace/.blitzlog", sessionId, directory }) {
  await mkdir(archiveDir, { recursive: true })
  const dir = directory || process.cwd()
  const branch = (await run("git", ["-C", dir, "branch", "--show-current"])).stdout.trim()
  const commit = (await run("git", ["-C", dir, "rev-parse", "HEAD"])).stdout.trim()

  // Write metadata + working-tree WIP bundle BEFORE attempting the
  // session export. The export can fail or yield 0 bytes on the
  // session-archive path (e.g. when the server races the
  // session.deleted event during a tool-rejection episode). Writing
  // these first means the operator's recovery path is intact even when
  // the JSON export comes back empty. The host's watchdog uploads
  // /workspace/.blitzlog/* wholesale
  // (infra/aws/packer/scripts-docker-ubuntu/watchdog.sh:243-250), so anything
  // we land in this directory lands in the operator's recovery path
  // automatically.
  const metadata = JSON.stringify({ sessionId, branch, commit, timestamp: Date.now() })
  await writeFile(`${archiveDir}/metadata.json`, metadata)

  try {
    // `add -A` stages every WIP file (tracked + untracked).
    // `diff --cached` exports the staged tree against HEAD. `--binary`
    // keeps binary hunks intact so test fixtures and prebuilt images
    // survive in the recovery artifact. `--unified=10` matches git's
    // default context so the patch applies cleanly.
    await run("git", ["-C", dir, "add", "-A"])
    await sh(
      `git -C ${quote(dir)} diff --cached --binary --unified=10 > ${quote(`${archiveDir}/working-tree.patch`)}`,
    )
  } catch {}

  // The export comes last, isolated in its own try/catch so a failure
  // here (truncated output, non-zero exit, server already torn down)
  // can no longer take metadata.json / working-tree.patch down with it.
  // The 0-byte session-archive.json file may still be uploaded alongside
  // a populated recovery bundle — that's better than today's behavior
  // where the empty archive masks an otherwise-recoverable run.
  const dest = `${archiveDir}/session-archive-${sessionId}.json`
  try {
    // V2 moved the export under the session subcommand.
    await sh(`opencode session export ${quote(sessionId)} > ${quote(dest)}`)
  } catch {}

  return { dest, branch, commit }
}
