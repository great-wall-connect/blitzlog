// Container-side tool: triggers the in-container assisted-shutdown.sh
// which writes session artifacts to /workspace/.blitzlog/ and touches
// /workspace/.shutdown. The host's watchdog polls /workspace/.shutdown
// and does the AWS cleanup (S3 upload + EC2 terminate + lock release).
// The container itself has NO AWS credentials.
//
// V1 shipped this as a tool file under the opencode tools directory.
// OpenCode 2 registers tools from a plugin instead, so it lives here.
import { sh } from "../lib/shell.js"

export default {
  id: "blitzlog.shutdown",

  setup(ctx) {
    void ctx.tool.transform((editor) => {
      editor.add({
        name: "shutdown",
        description:
          "Shut down this assisted agent instance. Writes session artifacts to /workspace/.blitzlog/ for the host to upload to S3, and signals the host watchdog to terminate the EC2 instance. Use when the user says they are done, wants to shut down, or no longer needs the agent.",
        input: {
          type: "object",
          properties: {},
          additionalProperties: false,
        },
        async execute() {
          // Run assisted-shutdown.sh, which (in order):
          //   1. exports the session to /workspace/.blitzlog/session-archive-*.json
          //   2. writes /workspace/.blitzlog/metadata.json
          //   3. notifies the user via Telegram
          //   4. touches /workspace/.shutdown LAST, signaling the host
          // The touch is the LAST step so the host doesn't kill the container
          // mid-export. If we touched here first (as a previous version did),
          // the host's shutdown watcher (or production watchdog.sh) would
          // SIGTERM the container before the session could be archived.
          //
          // V2 tools return a structured result — a bare string is
          // rejected by the client with "t is not an Object".
          try {
            await sh("_SHUTDOWN_REASON=agent_requested /usr/local/bin/assisted-shutdown.sh");
          } catch (e) {
            return {
              content:
                `Shutdown FAILED (exit ${e?.code ?? "unknown"}): ${e?.message || e}. ` +
                "The host was NOT told to stop the agent — check the container log for the reason.",
            };
          }

          // Report whether the session actually made it out. The helper is
          // best-effort about the archive (the shutdown must proceed even if
          // the opencode CLI cannot be reached), so a successful exit does
          // not by itself mean the session was saved.
          const archived = await sh("ls /workspace/.blitzlog/session-archive-*.json 2>/dev/null || true")
            .catch(() => ({ stdout: "" }));

          return {
            content: archived.stdout.trim()
              ? "Shutdown signal sent and the session was archived. The host will finalize (artifact upload + instance release)."
              : "Shutdown signal sent, but NO session archive was produced — the opencode CLI could not be reached. The host will still finalize (artifact upload + instance release).",
          };
        },
      });
    });
  },
};
