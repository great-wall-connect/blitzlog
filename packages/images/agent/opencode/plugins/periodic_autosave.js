import { makeLogger } from "../lib/log.js"
import { gitAutosave } from "../lib/git-autosave.js"
import { sessionDirectory } from "../lib/session.js"

const SAVE_INTERVAL_MS = 5 * 60 * 1000

export default {
  id: "blitzlog.periodic-autosave",

  setup(ctx) {
    const log = makeLogger("periodic-autosave");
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
