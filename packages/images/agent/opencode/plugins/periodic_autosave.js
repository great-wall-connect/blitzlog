import { makeLogger } from "../lib/log.js"
import { gitAutosave } from "../lib/git-autosave.js"
import { sessionDirectory, makeSessionClaim } from "../lib/session.js"

const SAVE_INTERVAL_MS = 5 * 60 * 1000

export default {
  id: "blitzlog.periodic-autosave",

  setup(ctx) {
    const log = makeLogger("periodic-autosave");
    const claim = makeSessionClaim(ctx);
    let saveInterval = null;
    let sessionDirectoryPath = null;

    async function periodicSave() {
      try {
        const { autosaveBranch } = await gitAutosave({
          directory: sessionDirectoryPath,
          commitMessage: "autosave: periodic checkpoint",
        });
        if (!autosaveBranch) return;
        await log("info", `Periodic autosave pushed to ${autosaveBranch}`);
      } catch (e) {
        await log("error", `Periodic autosave failed: ${e?.message || e}`);
      }
    }

    void log("info", "PeriodicAutosave plugin initialized");

    const controller = new AbortController();
    void (async () => {
      for await (const event of ctx.event.subscribe({ signal: controller.signal })) {
        const sessionId = event?.data?.sessionID;
        if (!sessionId) continue;

        // One instance per location sees this session; only the owner
        // pushes the autosave branch.
        if (!(await claim(sessionId))) continue;

        if (event.type === "session.created") {
          sessionDirectoryPath = await sessionDirectory(ctx, event, sessionId);
          saveInterval = setInterval(() => periodicSave(), SAVE_INTERVAL_MS);
          await log("info", `Periodic autosave started for session: ${sessionId}`);
        }

        if (event.type === "session.deleted") {
          if (saveInterval) { clearInterval(saveInterval); saveInterval = null; }
          sessionDirectoryPath = null;
        }
      }
    })();

    return () => {
      controller.abort();
      if (saveInterval) { clearInterval(saveInterval); saveInterval = null; }
    };
  },
};
