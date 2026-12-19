import { makeLogger } from "../lib/log.js"
import { gitAutosave } from "../lib/git-autosave.js"
import { sessionDirectory, makeSessionClaim } from "../lib/session.js"
import { sh } from "../lib/shell.js"

const SIGNAL_PATH = "/workspace/.interrupted"
const POLL_INTERVAL_MS = 5 * 1000

export default {
  id: "blitzlog.spot-watchdog",

  setup(ctx) {
    const log = makeLogger("spot-watchdog");
    const claim = makeSessionClaim(ctx);
    let pollInterval = null;
    let triggered = false;
    let sessionDirectoryPath = null;

    async function emergencySave(sessionId) {
      if (triggered) return;
      triggered = true;

      try {
        await log("warn", "Spot interruption signal received — emergency save started");

        // 1. Force a fresh git autosave (preserves work-in-progress on
        //    the autosave branch, force-overwriting the previous tip).
        await gitAutosave({
          directory: sessionDirectoryPath,
          commitMessage: "autosave: spot interruption",
        });

        // 2. Trigger the same shutdown flow the user-invoked shutdown
        //    tool uses. assisted-shutdown.sh does:
        //      - exports session to /workspace/.blitzlog/session-archive-*.json
        //      - writes /workspace/.blitzlog/metadata.json with
        //        shutdownReason=spot_interruption
        //      - notifies Telegram
        //      - touches /workspace/.shutdown (host-side watcher detects
        //        this and SIGTERMs the container)
        // Single path for all shutdown triggers — the host's watchdog.sh
        // forks a [ -f .shutdown ] watcher that handles the SIGTERM kick
        // for both user-invoked and spot-interrupt shutdowns.
        await sh("_SHUTDOWN_REASON=spot_interruption /usr/local/bin/assisted-shutdown.sh");
      } catch (e) {
        await log("error", `Emergency save failed: ${e?.message || e}`);
      }
    }

    async function checkInterruptFlag(sessionId) {
      try {
        const fs = await import("node:fs/promises");
        await fs.access(SIGNAL_PATH);
        clearInterval(pollInterval);
        pollInterval = null;
        await emergencySave(sessionId);
      } catch {}
    }

    void log("info", `SpotWatchdog plugin initialized (watching ${SIGNAL_PATH})`);

    const controller = new AbortController();
    void (async () => {
      for await (const event of ctx.event.subscribe({ signal: controller.signal })) {
        const sessionId = event?.data?.sessionID;
        if (!sessionId) continue;

        // One instance per location sees this session; only the owner
        // runs the emergency save.
        if (!(await claim(sessionId))) continue;

        if (event.type === "session.created") {
          sessionDirectoryPath = await sessionDirectory(ctx, event, sessionId);
          pollInterval = setInterval(() => checkInterruptFlag(sessionId), POLL_INTERVAL_MS);
          await log("info", `Spot-interrupt polling started for session: ${sessionId}`);
        }

        if (event.type === "session.deleted") {
          if (pollInterval) { clearInterval(pollInterval); pollInterval = null; }
          sessionDirectoryPath = null;
        }
      }
    })();

    return () => {
      controller.abort();
      if (pollInterval) { clearInterval(pollInterval); pollInterval = null; }
    };
  },
};
