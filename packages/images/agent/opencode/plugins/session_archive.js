import { makeLogger } from "../lib/log.js"
import { archiveSession } from "../lib/session-archive.js"
import { sessionDirectory } from "../lib/session.js"

export default {
  id: "blitzlog.session-archive",

  setup(ctx) {
    const log = makeLogger("session-archive");

    async function writeArchive(sessionId, event) {
      try {
        const directory = await sessionDirectory(ctx, event, sessionId);
        await archiveSession({ sessionId, directory });
        await log("info", `Session archived: ${sessionId}`);
      } catch (e) {
        await log("error", `Failed to archive session: ${e?.message || e}`);
      }
    }

    const controller = new AbortController();
    void (async () => {
      for await (const event of ctx.event.subscribe({ signal: controller.signal })) {
        const sessionId = event?.data?.sessionID;
        if (!sessionId) continue;

        if (event.type === "session.created") {
          await log("info", `Session created: ${sessionId}`);
        }
        // V1 archived on `session.compacted`; OpenCode 2 renamed the
        // compaction events (session.compact / session.compaction.*),
        // and the one that means "the summary landed" is
        // session.compaction.ended.
        if (event.type === "session.idle" || event.type === "session.compaction.ended") {
          await writeArchive(sessionId, event);
        }
        if (event.type === "session.deleted") {
          await writeArchive(sessionId, event);
        }
      }
    })();

    return () => controller.abort();
  },
};
