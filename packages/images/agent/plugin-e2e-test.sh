#!/usr/bin/env bash
# packages/images/agent/plugin-e2e-test.sh — runs a real session through
# the shipped opencode plugins inside the built image and asserts their
# side effects.
#
# The smoke test proves the plugins LOAD. This proves they RUN.
#
# The plugins' behaviour is what changed in the OpenCode 2 migration:
# the idle heartbeat keyed on an event that no longer exists, the
# session id moved from event.properties to event.data, and the
# session archive fired on an event that was renamed. A plugin that
# fails to load is silent, and so is a plugin that loads but never
# fires — and the consequence of a dead heartbeat is the host's idle
# deadline firing under a working agent, with no error anywhere.
#
# The container has no model credentials, so the session runs against a
# mock OpenAI-compatible provider on loopback. Using the BYO provider
# path also exercises that config shape (OPENCODE_BASE_URL + an
# explicit models map).
#
# Asserted:
#   * /workspace/.activity          — the idle watchdog's heartbeat
#   * /workspace/.shutdown          — the shutdown tool ran
#   * /workspace/.blitzlog/session-archive-*.json — the session archive
#   * autosave/issue-*              — the idle autosave's branch
set -euo pipefail

WORKSPACE="${E2E_WORKSPACE:-/workspace}"
REPO_DIR="$WORKSPACE/repo"
ARTIFACTS="$WORKSPACE/.blitzlog"
ORIGIN_DIR="$WORKSPACE/origin.git"
MOCK_PORT="${E2E_MOCK_PORT:-8099}"
MODEL="mock-model"

fail() {
    echo "FAIL: $*" >&2
    exit 1
}

cleanup() {
    [ -n "${MOCK_PID:-}" ] && kill "$MOCK_PID" 2>/dev/null || true
    opencode service stop >/dev/null 2>&1 || true
}
trap cleanup EXIT

# The plugins read their intervals from the environment at LOAD time, so
# these have to be in the environment of the service process — not just
# of the `opencode run` below.
#
# The idle autosave at 0 minutes means "as soon as the session goes
# idle" instead of five minutes later. The plugin's own shutdown timer
# stays OFF (0): the shutdown in this test comes from the tool the
# model calls, which is the path the user actually takes.
export BLITZLOG_IDLE_AUTOSAVE_MINUTES=0
export BLITZLOG_IDLE_PING_MINUTES=0
export BLITZLOG_IDLE_SHUTDOWN_MINUTES=0

echo "==> preparing a scratch repository"
# The autosave pushes to `origin`, so the scratch repo needs a remote.
rm -rf "$REPO_DIR" "$ARTIFACTS" "$ORIGIN_DIR"
mkdir -p "$REPO_DIR" "$ARTIFACTS"
git init -q --bare "$ORIGIN_DIR"
git init -q "$REPO_DIR"
cd "$REPO_DIR"
git config user.email "e2e@example.com"
git config user.name "E2E"
git remote add origin "$ORIGIN_DIR"
echo "scratch" > README.md
git add -A
git commit -q -m "scratch"
git push -q -u origin HEAD

echo "==> starting the mock provider"
cat > /tmp/mock-provider.py <<'PY'
import json
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

MODEL = "mock-model"
STATE = {"tool_sent": False}


def chunk(delta, finish=None):
    return {
        "id": "chatcmpl-e2e",
        "object": "chat.completion.chunk",
        "created": 1,
        "model": MODEL,
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
    }


def sse(payloads):
    out = ["data: " + json.dumps(p) + "\n\n" for p in payloads]
    out.append("data: [DONE]\n\n")
    return "".join(out).encode()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        length = int(self.headers.get("content-length") or 0)
        body = self.rfile.read(length).decode("utf-8", "replace")
        # opencode asks the model to name the session first; that one
        # gets a plain title. The first real step calls the shutdown
        # tool, and every step after it gets plain text — a mock that
        # keeps calling the tool would loop until the step limit and
        # the session would never go idle.
        if "You name conversations" in body:
            payloads = [chunk({"role": "assistant", "content": "scratch session"})]
        elif not STATE["tool_sent"]:
            STATE["tool_sent"] = True
            payloads = [
                chunk(
                    {
                        "role": "assistant",
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": "call_e2e",
                                "type": "function",
                                "function": {"name": "shutdown", "arguments": "{}"},
                            }
                        ],
                    }
                ),
                chunk({}, "tool_calls"),
            ]
        else:
            payloads = [
                chunk({"role": "assistant", "content": "The instance is shutting down."}),
                chunk({}, "stop"),
            ]
        payload = sse(payloads)
        self.send_response(200)
        self.send_header("content-type", "text/event-stream")
        self.send_header("content-length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self):
        payload = json.dumps(
            {"object": "list", "data": [{"id": MODEL, "object": "model", "created": 1}]}
        ).encode()
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


ThreadingHTTPServer(("127.0.0.1", int(sys.argv[1])), Handler).serve_forever()
PY
python3 /tmp/mock-provider.py "$MOCK_PORT" &
MOCK_PID=$!

echo "==> writing the opencode config"
mkdir -p "$HOME/.config/opencode"
cat > "$HOME/.config/opencode/opencode.json" <<EOF
{
  "\$schema": "https://opencode.ai/config.json",
  "model": "local/$MODEL",
  "default_agent": "build",
  "agents": {
    "build": {
      "steps": 20
    }
  },
  "providers": {
    "local": {
      "package": "@opencode/ai/providers/openai-compatible",
      "settings": {
        "baseURL": "http://127.0.0.1:$MOCK_PORT/v1",
        "apiKey": "e2e"
      },
      "models": {
        "$MODEL": {
          "name": "Mock",
          "capabilities": { "tools": true },
          "limit": { "context": 128000, "output": 4096 }
        }
      }
    }
  }
}
EOF

echo "==> installing the plugins and starting the service"
/usr/local/bin/install-opencode-plugins.sh
opencode service set hostname 127.0.0.1 >/dev/null
# A generated password, not a literal: a hard-coded "user:password"
# in a curl invocation is what a secret scanner flags, and the
# entrypoint avoids the same pattern the same way.
E2E_PASSWORD="$(openssl rand -hex 16)"
opencode service set password "$E2E_PASSWORD" >/dev/null
opencode service start >/dev/null

# Capture the server's event stream. The plugins react to events, so
# when an assertion below fails, the question is always "did the event
# fire?" — and this is the answer.
EVENTS=/tmp/events.txt
: > "$EVENTS"
(timeout 300 curl -sN -u "opencode:${E2E_PASSWORD}" http://127.0.0.1:49374/api/event \
    > "$EVENTS" 2>/dev/null &)
echo_event_types() {
    python3 - "$EVENTS" <<'PY' 2>/dev/null || true
import json
import sys

seen = []
for line in open(sys.argv[1]):
    line = line.strip()
    if not line.startswith("data: "):
        continue
    try:
        event = json.loads(line[6:])
    except Exception:
        continue
    kind = event.get("type")
    if kind and kind not in seen:
        seen.append(kind)
print("    events: " + (", ".join(seen) if seen else "(none captured)"))
PY
}

# The server boots a location's services lazily: the first plugin-list
# query triggers the boot and answers before the plugins have
# registered, so the check has to ask again.
echo "==> waiting for the plugins to load"
i=0
while [ "$i" -lt 30 ]; do
    if opencode api get /api/plugin 2>/dev/null | grep -q '"blitzlog.shutdown"'; then
        break
    fi
    i=$((i + 1))
    sleep 1
done
opencode api get /api/plugin 2>/dev/null | grep -q '"blitzlog.shutdown"' \
    || fail "the plugins did not load into the server"

echo "==> running a session (the model calls the shutdown tool)"
cd "$REPO_DIR"
timeout 180 opencode run --agent build "please shut this instance down" 2>&1 | tail -15

# The plugin's effects land asynchronously: the session goes idle after
# the run returns, and the idle timers fire from there.
wait_for() {
    local what="$1"
    shift
    i=0
    while [ "$i" -lt 30 ]; do
        if "$@" >/dev/null 2>&1; then
            return 0
        fi
        i=$((i + 1))
        sleep 1
    done
    echo "    the events the server emitted were:" >&2
    echo_event_types >&2
    fail "$what never appeared"
}

echo "==> asserting the plugins' side effects"

wait_for "the idle watchdog's heartbeat (/workspace/.activity)" \
    test -s "$WORKSPACE/.activity"

wait_for "the shutdown tool's sentinel (/workspace/.shutdown)" \
    test -f "$WORKSPACE/.shutdown"

wait_for "the session archive" \
    sh -c "ls -S '$ARTIFACTS'/session-archive-*.json 2>/dev/null | head -1 | xargs -r test -s"

wait_for "the session metadata" \
    sh -c "test -s '$ARTIFACTS'/metadata.json"

wait_for "the idle autosave's branch" \
    sh -c "git -C '$REPO_DIR' branch --list 'autosave/issue-*' | grep -q ."

echo "activity:      $(cat "$WORKSPACE/.activity")"
echo "archive:       $(ls "$ARTIFACTS"/session-archive-*.json 2>/dev/null) ($(wc -c < "$(ls "$ARTIFACTS"/session-archive-*.json 2>/dev/null | head -1)" 2>/dev/null || echo 0) bytes)"
echo "metadata:      $(cat "$ARTIFACTS"/metadata.json 2>/dev/null || echo '(none)')"
echo "autosave:      $(git -C "$REPO_DIR" branch --list 'autosave/issue-*' | tr -d ' *')"

echo "plugin-e2e-test: all checks passed"
