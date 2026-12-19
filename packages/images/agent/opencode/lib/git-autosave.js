import { run } from "./shell.js"

export async function gitAutosave({ directory, commitMessage }) {
  const issueNumber = process.env.ISSUE_NUMBER || "unknown"
  const currentBranch = (await run("git", ["-C", directory, "branch", "--show-current"])).stdout.trim()
  if (!currentBranch) return { branch: null, autosaveBranch: null }
  const autosaveBranch = `autosave/issue-${issueNumber}`

  await run("git", ["-C", directory, "add", "-A"])
  await run("git", ["-C", directory, "commit", "--no-verify", "-m", commitMessage]).catch(() => {})
  await run("git", ["-C", directory, "branch", "-f", autosaveBranch, "HEAD"])
  await run("git", ["-C", directory, "push", "--force", "--no-verify", "origin", autosaveBranch])
  await run("git", ["-C", directory, "checkout", currentBranch]).catch(() => {})

  return { branch: currentBranch, autosaveBranch }
}
