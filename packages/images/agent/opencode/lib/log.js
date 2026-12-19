// Plugin logging.
//
// OpenCode 2's plugin context has no client.app.log, so the plugins
// write to the file the host already collects.
//
// /var/log/blitzlog/opencode.log is bind-mounted from the host, so a
// plugin message lands next to the entrypoint's own lines — visible to
// the operator and to the watchdog's provider-error greps, which read
// the same file.
import { appendFile } from "node:fs/promises"

const LOG_PATH = process.env.BLITZLOG_OPENCODE_LOG || "/var/log/blitzlog/opencode.log"

export function makeLogger(service) {
  return async (level, message) => {
    try {
      await appendFile(
        LOG_PATH,
        `[${new Date().toISOString()}] ${service} ${level}: ${message}\n`,
      )
    } catch {}
  }
}
