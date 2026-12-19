import { makeLogger } from "../lib/log.js"
import { archiveSession } from "../lib/session-archive.js"
import { sessionDirectory, makeSessionClaim } from "../lib/session.js"

export default {
  id: "blitzlog.session-archive",

  setup(ctx) {
    const log = makeLogger("session-archive");
    const claim = makeSessionClaim(ctx);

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

        // One instance per location sees this session; only the owner
        // writes the archive.
        if (!(await claim(sessionId))) continue;

        if (event.type === "session.created") {
          await log("info", `Session created: ${sessionId}`);
        }
        // V1 archived on `session.idle` and `session.compacted`.
        // OpenCode 2 renamed the compaction events (session.compact /
        // session.compaction.*), and the one that means "the summary
        // landed" is session.compaction.ended.
        //
        // `session.idle` is NOT emitted when a turn ends — the
        // session's execution events are (succeeded / failed /
        // interrupted). Keying the archive on `session.idle` alone
        // meant the transcript was never written: the agent finished
        // its work and left no trace.
        if (
          event.type === "session.idle" ||
          event.type === "session.compaction.ended" ||
          event.type === "session.execution.succeeded" ||
          event.type === "session.execution.failed" ||
          event.type === "session.execution.interrupted"
        ) {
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
