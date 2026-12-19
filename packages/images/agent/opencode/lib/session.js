// Where the agent's work happens.
//
// Blitzlog's plugins are installed globally ($HOME/.config/opencode),
// so ctx.location is the location the plugin instance was loaded for —
// which is not necessarily the repository the agent is working in. The
// autosave has to touch the repository, so the session's own location
// is the source of truth: the event envelope carries it, and the
// session record is the fallback.
export async function sessionDirectory(ctx, event, sessionID) {
  const fromEvent = event?.location?.directory
  if (fromEvent) return fromEvent

  try {
    const session = await ctx.session.get({ sessionID })
    const directory = session?.location?.directory
    if (directory) return directory
  } catch {}

  return ctx.location?.directory
}

// Claim ownership of a session.
//
// OpenCode 2 loads a global plugin once per LOCATION, and the server
// boots two of them here: the service's own location (the agent's
// HOME) and the session's location (the repository). Both instances
// see the same session events, so without a claim the user gets two
// idle pings, the autosave branch is written twice (and the two writes
// race on the branch ref), and the heartbeat's temp file is renamed
// out from under the other instance.
//
// ctx.storage is scoped by the plugin id and shared across locations,
// so it is the one place that can arbitrate between the instances.
// The answer is cached per session: the storage is consulted once, not
// once per event.
export function makeSessionClaim(ctx) {
  const owned = new Map()

  return async function claim(sessionID) {
    if (!sessionID) return true
    if (owned.has(sessionID)) return owned.get(sessionID)

    let win
    try {
      const key = `session-claim:${sessionID}`
      const seen = await ctx.storage.get(key)
      if (seen) {
        win = false
      } else {
        await ctx.storage.set(key, { claimedAt: Date.now() })
        win = true
      }
    } catch {
      // Storage unavailable: act rather than go quiet.
      win = true
    }

    owned.set(sessionID, win)
    return win
  }
}
