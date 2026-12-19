import { makeLogger } from "../lib/log.js"
import { gitAutosave } from "../lib/git-autosave.js"
import { telegramNotify } from "../lib/telegram.js"
import { sessionDirectory, makeSessionClaim } from "../lib/session.js"
import { sh } from "../lib/shell.js"

// The agent-activity heartbeat.
//
// The host's idle deadline reads this file: while the session is
// active the plugin refreshes it, and when the session goes idle the
// refreshes stop, so the timestamp goes stale and the host stops the
// run. It carries the epoch milliseconds of the last activity, so the
// host does not have to trust a bind mount's mtime.
//
// It is a separate file from /workspace/.idle on purpose. `.idle` is
// created by the host before the container starts, so its mtime cannot
// tell "the agent is busy" from "the plugin has never run" — and a
// stale `.idle` would fire the host's deadline during the container's
// bootstrap. `.activity` only exists once the plugin has written it,
// so "no file" means "no idle deadline yet".
const ACTIVITY_PATH = "/workspace/.activity";

// How often the heartbeat is rewritten. The agent streams many message
// parts per response and the deadline is measured in hours, so
// writing on every part would be pure noise.
const ACTIVITY_WRITE_INTERVAL_MS = 15 * 1000;

const MINUTE_MS = 60 * 1000;

// The events that mean "the agent is working".
//
// V1 keyed the heartbeat on `message.part.updated`. OpenCode 2 has no
// such event — it was renamed, and the replacement is a set. These are
// the events a turn actually emits.
const ACTIVITY_EVENTS = new Set([
  "session.execution.started",
  "session.step.started",
  "session.text.delta",
  "session.tool.called",
  "session.tool.progress",
  "session.reasoning.delta",
  "session.message.content.updated",
]);

// The events that mean "the turn is over".
//
// V1 keyed the idle timers on `session.idle`. OpenCode 2 does not emit
// that when a turn ends: the session's execution events do —
// session.execution.succeeded, .failed and .interrupted. Without this,
// the idle ping, the idle autosave and the plugin's own idle shutdown
// never happen, and the agent looks perfectly healthy while it does
// none of them.
//
// `session.idle` stays in the set: it is still in V2's event
// catalogue, and if it ever fires it means the same thing.
const IDLE_EVENTS = new Set([
  "session.idle",
  "session.execution.succeeded",
  "session.execution.failed",
  "session.execution.interrupted",
]);

// The intervals. The defaults are the values this plugin has always
// used, so a container that sets none of them behaves exactly as it
// did before.
//
//   BLITZLOG_IDLE_AUTOSAVE_MINUTES  the idle checkpoint commit
//   BLITZLOG_IDLE_PING_MINUTES      the Telegram "I am idle" notice
//   BLITZLOG_IDLE_SHUTDOWN_MINUTES  the plugin's OWN shutdown timer;
//                                   0 switches it off, which is what
//                                   the host does when the HOST owns
//                                   the deadline — two timers racing
//                                   would send the user two Telegram
//                                   notices for one shutdown
//   BLITZLOG_IDLE_DEADLINE_MINUTES  the deadline the host will
//                                   enforce, for the ping message
//                                   only; 0 means "unknown"
function envMinutes(name, fallback) {
  const raw = process.env[name];
  if (raw === undefined || raw === null || raw === "") return fallback;
  const parsed = Number.parseInt(raw, 10);
  if (!Number.isFinite(parsed) || parsed < 0) return fallback;
  return parsed;
}

const AUTOSAVE_MINUTES = envMinutes("BLITZLOG_IDLE_AUTOSAVE_MINUTES", 5);
const PING_MINUTES = envMinutes("BLITZLOG_IDLE_PING_MINUTES", 35);
const SHUTDOWN_MINUTES = envMinutes("BLITZLOG_IDLE_SHUTDOWN_MINUTES", 180);
const HOST_DEADLINE_MINUTES = envMinutes("BLITZLOG_IDLE_DEADLINE_MINUTES", 0);

// The deadline the user should be told about: the plugin's own timer
// when it is on, otherwise the host's.
const DEADLINE_MINUTES =
  SHUTDOWN_MINUTES > 0 ? SHUTDOWN_MINUTES : HOST_DEADLINE_MINUTES;

function formatDuration(minutes) {
  const h = Math.floor(minutes / 60);
  const m = minutes % 60;
  if (h && m) return `${h}h${m}m`;
  if (h) return `${h}h`;
  return `${m}m`;
}

export default {
  id: "blitzlog.idle-watchdog",

  setup(ctx) {
    const log = makeLogger("idle-watchdog");
    const claim = makeSessionClaim(ctx);

    let autosaveTimer = null;
    let pingTimer = null;
    let shutdownTimer = null;
    let idleSessionId = null;
    let idleDirectory = null;
    let lastActivityWrite = 0;

    function clearTimers() {
      if (autosaveTimer) { clearTimeout(autosaveTimer); autosaveTimer = null; }
      if (pingTimer) { clearTimeout(pingTimer); pingTimer = null; }
      if (shutdownTimer) { clearTimeout(shutdownTimer); shutdownTimer = null; }
      idleSessionId = null;
      idleDirectory = null;
    }

    // Refresh the activity heartbeat. Best-effort: a failed write must
    // not break the agent's session, and the host's run-length cap does
    // not depend on it.
    //
    // The write is atomic (write to a sibling, then rename). A plain
    // write truncates the file first, and the host polls it — a reader
    // that caught the file between the truncate and the write would see
    // an empty heartbeat, which looks like an agent that has been silent
    // since the beginning of time.
    async function touchActivity() {
      const now = Date.now();
      if (now - lastActivityWrite < ACTIVITY_WRITE_INTERVAL_MS) return;
      lastActivityWrite = now;
      try {
        const fs = await import("node:fs/promises");
        // The temp name carries the pid: OpenCode 2 loads a global
        // plugin once per LOCATION, so two instances of this plugin
        // write the same heartbeat — with the same temp file they
        // would race each other into an ENOENT rename.
        const tmp = `${ACTIVITY_PATH}.${process.pid}.tmp`;
        await fs.writeFile(tmp, String(now));
        await fs.rename(tmp, ACTIVITY_PATH);
      } catch (e) {
        await log("warn", `Could not write the activity heartbeat: ${e?.message || e}`);
      }
    }

    async function autosave() {
      try {
        await log("info", `Autosave timer fired for session: ${idleSessionId}`);
        const { autosaveBranch } = await gitAutosave({
          directory: idleDirectory,
          commitMessage: "autosave: idle checkpoint",
        });
        if (!autosaveBranch) return;
        await log("info", `Autosave pushed to ${autosaveBranch}`);
      } catch (e) {
        await log("error", `Autosave failed: ${e?.message || e}`);
      }
    }

    async function telegramPing() {
      try {
        await log("info", `Telegram ping timer fired`);
        const remaining = DEADLINE_MINUTES - PING_MINUTES;
        const text =
          DEADLINE_MINUTES > 0 && remaining > 0
            ? `\u{1FAE0} Assisted agent idle ${PING_MINUTES}min. Will shut down in ~${formatDuration(remaining)} without activity.`
            : `\u{1FAE0} Assisted agent idle ${PING_MINUTES}min. No further activity yet.`;
        await telegramNotify({ text });
      } catch (e) {
        await log("error", `Telegram ping failed: ${e?.message || e}`);
      }
    }

    async function idleShutdown() {
      try {
        await log("info", `Idle shutdown timer fired, initiating shutdown`);
        await sh("_SHUTDOWN_REASON=idle_timeout /usr/local/bin/assisted-shutdown.sh");
      } catch (e) {
        await log("error", `Idle shutdown failed: ${e?.message || e}`);
      }
    }

    void log(
      "info",
      `IdleWatchdog plugin initialized (autosave=${AUTOSAVE_MINUTES}m, ping=${PING_MINUTES}m, ` +
        `shutdown=${SHUTDOWN_MINUTES > 0 ? `${SHUTDOWN_MINUTES}m` : "host-managed"}, ` +
        `host-deadline=${HOST_DEADLINE_MINUTES > 0 ? `${HOST_DEADLINE_MINUTES}m` : "unknown"}, ` +
        `location=${ctx.location?.directory ?? "unknown"})`,
    );

    const controller = new AbortController();
    void (async () => {
      for await (const event of ctx.event.subscribe({ signal: controller.signal })) {
        const sessionId = event?.data?.sessionID;
        if (!sessionId) continue;

        // One instance per location sees this session; only the owner
        // acts on it.
        if (!(await claim(sessionId))) continue;

        if (IDLE_EVENTS.has(event.type)) {
          clearTimers();
          idleSessionId = sessionId;
          idleDirectory = await sessionDirectory(ctx, event, sessionId);
          autosaveTimer = setTimeout(() => autosave(), AUTOSAVE_MINUTES * MINUTE_MS);
          pingTimer = setTimeout(() => telegramPing(), PING_MINUTES * MINUTE_MS);
          if (SHUTDOWN_MINUTES > 0) {
            shutdownTimer = setTimeout(() => idleShutdown(), SHUTDOWN_MINUTES * MINUTE_MS);
          }
          await log("info", `Session idle: ${sessionId}. Timers started.`);
        }

        if (ACTIVITY_EVENTS.has(event.type)) {
          // The agent is doing something. Refresh the heartbeat so the
          // host's idle deadline does not fire under a working agent.
          await touchActivity();
          if (idleSessionId) {
            await log("info", `Session reactivated (${event.type}): ${sessionId}. Timers cleared.`);
            clearTimers();
          }
        }

        if (event.type === "session.deleted") {
          clearTimers();
        }
      }
    })();

    return () => {
      controller.abort();
      clearTimers();
    };
  },
};
