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
