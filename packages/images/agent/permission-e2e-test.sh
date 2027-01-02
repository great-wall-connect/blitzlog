#!/usr/bin/env bash
# packages/images/agent/permission-e2e-test.sh — proves the agent can
# use the container's scratch space without a permission prompt.
#
# Issue #250: opencode asks before a tool touches a path outside the
# project, and an unattended run has nobody to answer — the CLI
# auto-rejects the call, the agent loses the path it was working on
# and stops. That is what happened to the run for issue #241: it
# downloaded a signing certificate into /tmp, was auto-rejected, and
# the run then exited 0 having changed nothing.
#
# The session runs against a mock OpenAI-compatible provider on
# loopback (the same trick plugin-e2e-test.sh uses), so the check
# needs no model credentials. The model is told to write a file under
# /tmp, read it back and download one — the exact shape of the call
# that was refused.
#
# The permissions the config carries are read from the entrypoint
# itself rather than copied here: a copy would drift, and the test
# would then prove nothing about the image.
#
# The check runs twice, once per OpenCode version, because the two
# do not share a config dialect:
#
#   * OpenCode 2 reads the `permissions` ARRAY, and its built-in agent
#     rules allow everything — so the array's external_directory rule
#     states the posture rather than changing the outcome.
#   * OpenCode 1 reads the `permission` MAP, and its built-in default
#     asks for every path outside opencode's own scratch dir
#     (/tmp/opencode) — so there the rule is what stops the ask. The
#     run for issue #241 was on OpenCode 1.
#
# OpenCode 1 REFUSES a config that carries the V2 array ("V2
# permissions are not supported by OpenCode V1"), so the OpenCode 1
# leg renders the SAME policy in the dialect OpenCode 1 understands.
# The control leg then drops the external_directory rule and asserts
# that OpenCode 1 refuses the call — without it, the check would pass
# on the built-in default alone and prove nothing.
#
# Asserted:
#   * the effective permissions carry an explicit external_directory
#     decision for the scratch space;
#   * the run asked for no permission at all;
#   * the file was written, read back and downloaded;
#   * on OpenCode 1, the same run WITHOUT the rule is refused.
set -euo pipefail

WORKSPACE="${E2E_WORKSPACE:-/workspace}"
REPO_DIR="$WORKSPACE/repo"
MOCK_PORT="${E2E_MOCK_PORT:-8098}"
MODEL="mock-model"
SCRATCH="/tmp/blitzlog-e2e"
ENTRYPOINT="${E2E_ENTRYPOINT:-/usr/local/bin/entrypoint.sh}"
# The OpenCode 1 CLI is the version the bug happened on. It is not in
# the image (the image ships OpenCode 2), so the test installs it.
V1_PACKAGE="opencode-ai@1.19.6"
V1_PREFIX="${E2E_V1_PREFIX:-/tmp/opencode-v1}"
V1_HOME="${E2E_V1_HOME:-/tmp/opencode-v1-home}"

fail() {
    echo "FAIL: $*" >&2
    exit 1
}

cleanup() {
    [ -n "${MOCK_PID:-}" ] && kill "$MOCK_PID" 2>/dev/null || true
    opencode service stop >/dev/null 2>&1 || true
}
trap cleanup EXIT

echo "==> preparing a scratch repository"
rm -rf "$REPO_DIR" "$SCRATCH"
mkdir -p "$REPO_DIR"
git init -q "$REPO_DIR"
cd "$REPO_DIR"
git config user.email "e2e@example.com"
git config user.name "E2E"
echo "scratch" > README.md
git add -A
git commit -q -m "scratch"

# The policy the entrypoint renders, in OpenCode 2's dialect.
#
# The array is a shell single-quoted string, so it ends at the first
# `'` — the JSON inside it uses double quotes only. A parse failure
# here is a failure of the test, not a skip: the image would be
# running a policy nobody has read.
read_permissions() {
    python3 - "$ENTRYPOINT" <<'PY'
import json
import re
import sys

text = open(sys.argv[1]).read()
match = re.search(r"^opencode_permissions='(.*?)'\n", text, re.MULTILINE | re.DOTALL)
if match is None:
    sys.exit("the entrypoint must define opencode_permissions")
rules = json.loads(match.group(1))
if not isinstance(rules, list) or not rules:
    sys.exit("opencode_permissions must be a non-empty array of rules")
print(json.dumps(rules))
PY
}

PERMISSIONS="$(read_permissions)" || fail "could not read the permissions out of $ENTRYPOINT"

# The same policy in OpenCode 1's dialect: the `permission` MAP.
#
# OpenCode 1 keys its rules by permission name and matches the LAST
# rule, so the map's key order is the array's order, and a rule on
# the wildcard resource "*" becomes the map's plain-string form.
# The two tool names OpenCode renamed are mapped back.
render_v1_permissions() {
    python3 - "$1" <<'PY'
import json
import sys

# OpenCode 2's names for the tools OpenCode 1 calls something else.
V1_ACTIONS = {"shell": "bash", "subagent": "task"}

rules = json.loads(sys.argv[1])
policy = {}
for rule in rules:
    action = V1_ACTIONS.get(rule["action"], rule["action"])
    existing = policy.get(action)
    if existing is None:
        existing = {}
        policy[action] = existing
    existing[rule["resource"]] = rule["effect"]

# A permission with one rule on the wildcard resource is the map's
# plain-string form; anything else needs the per-resource object.
result = {}
for action, resources in policy.items():
    if list(resources) == ["*"]:
        result[action] = next(iter(resources.values()))
    else:
        result[action] = resources
print(json.dumps(result))
PY
}

V1_PERMISSIONS="$(render_v1_permissions "$PERMISSIONS")" \
    || fail "could not render the policy in OpenCode 1's dialect"
# The control: the same policy without the scratch space.
V1_PERMISSIONS_NO_RULE="$(printf '%s' "$V1_PERMISSIONS" | python3 -c "
import json
import sys
policy = json.load(sys.stdin)
policy.pop('external_directory', None)
print(json.dumps(policy))
")" || fail "could not render the control policy"

echo "==> starting the mock provider"
cat > /tmp/mock-provider.py <<'PY'
import json
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

MODEL = "mock-model"
# One entry per conversation: the state is keyed by the prompt, so
# several conversations can share one mock.
STATE = {}
PAYLOAD = "downloaded\n"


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
        try:
            request = json.loads(body)
        except ValueError:
            request = {}
        messages = request.get("messages", [])
        prompt = ""
        for message in messages:
            if message.get("role") == "user":
                prompt = message.get("content") or ""
        # The session-title request carries no tools (OpenCode 1's
        # title prompt says "You are a title generator", OpenCode 2's
        # says "You name conversations" — so key on the tools, not on
        # the wording).
        if not request.get("tools"):
            payloads = [chunk({"role": "assistant", "content": "scratch session"})]
        elif prompt not in STATE:
            STATE[prompt] = True
            # The shell tool is named "bash" on OpenCode 1 and "shell"
            # on OpenCode 2 — the mock asks for the one the run was
            # offered.
            names = [tool.get("function", {}).get("name") for tool in request.get("tools", [])]
            shell = "bash" if "bash" in names else "shell"
            command = (
                f"mkdir -p {SCRATCH} "
                f"&& printf 'scratch\\n' > {SCRATCH}/probe.txt "
                f"&& cat {SCRATCH}/probe.txt "
                f"&& curl -fsS http://127.0.0.1:{PORT}/download -o {SCRATCH}/downloaded.txt "
                f"&& cat {SCRATCH}/downloaded.txt"
            )
            payloads = [
                chunk(
                    {
                        "role": "assistant",
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": "call_e2e",
                                "type": "function",
                                "function": {"name": shell, "arguments": json.dumps({"command": command})},
                            }
                        ],
                    }
                ),
                chunk({}, "tool_calls"),
            ]
        else:
            # Every step after the tool call gets plain text — a mock
            # that keeps calling the tool would loop until the step
            # limit and the session would never go idle.
            payloads = [
                chunk({"role": "assistant", "content": "done"}),
                chunk({}, "stop"),
            ]
        payload = sse(payloads)
        self.send_response(200)
        self.send_header("content-type", "text/event-stream")
        self.send_header("content-length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self):
        # The file the agent downloads into the scratch space.
        if self.path == "/download":
            payload = PAYLOAD.encode()
            self.send_response(200)
            self.send_header("content-type", "text/plain")
        else:
            payload = json.dumps(
                {"object": "list", "data": [{"id": MODEL, "object": "model", "created": 1}]}
            ).encode()
            self.send_response(200)
            self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


PORT = int(sys.argv[1])
SCRATCH = sys.argv[2]
ThreadingHTTPServer(("127.0.0.1", PORT), Handler).serve_forever()
PY
python3 /tmp/mock-provider.py "$MOCK_PORT" "$SCRATCH" &
MOCK_PID=$!

# The scratch space is the one thing the legs share, so each leg
# starts from an empty one — a leg must not pass on the previous
# leg's files.
reset_scratch() {
    rm -rf "$SCRATCH"
}

# Did the run ask for a permission?
#
# The message is the same in both versions: the CLI prints it and
# auto-rejects the call, because nobody is there to answer.
asked_for_a_permission() {
    grep -q "permission requested" "$1"
}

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
  "permissions": ${PERMISSIONS},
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

echo "==> starting the service"
opencode service set hostname 127.0.0.1 >/dev/null
# A generated password, not a literal: a hard-coded "user:password"
# in a curl invocation is what a secret scanner flags.
E2E_PASSWORD="$(openssl rand -hex 16)"
opencode service set password "$E2E_PASSWORD" >/dev/null
opencode service start >/dev/null

i=0
SERVICE_URL=""
while [ "$i" -lt 30 ]; do
    SERVICE_URL="$(opencode service status 2>/dev/null | head -1)"
    case "$SERVICE_URL" in
        http://*) break ;;
    esac
    i=$((i + 1))
    sleep 1
done
case "$SERVICE_URL" in
    http://*) ;;
    *) fail "the opencode service did not start" ;;
esac

echo "==> checking the effective permissions"
# The server's own view of what it resolved for the build agent — the
# agent the session below will run as. The config has to carry the
# decision, not inherit it: an inherited default is one opencode
# release away from asking.
#
# The server boots a location's services lazily, and the first query
# triggers the boot and answers before the config has been applied to
# the agents — so the check asks again, the way the plugin end-to-end
# test asks for the plugin list.
cd "$REPO_DIR"
AGENT_PERMISSIONS=""
i=0
while [ "$i" -lt 30 ]; do
    AGENT_PERMISSIONS="$(opencode debug agents 2>/dev/null | python3 -c "
import json
import sys

raw = sys.stdin.read()
start = raw.find('[')
if start < 0:
    sys.exit(1)
for agent in json.loads(raw[start:]):
    if agent.get('id') == 'build':
        print(json.dumps(agent.get('permissions', [])))
        break
else:
    sys.exit('the build agent is not registered')
" 2>/dev/null)" || AGENT_PERMISSIONS=""
    case "$AGENT_PERMISSIONS" in
        *external_directory*) break ;;
    esac
    i=$((i + 1))
    sleep 1
done
[ -n "$AGENT_PERMISSIONS" ] || fail "could not read the build agent's permissions from the server"

echo "    effective permissions: $AGENT_PERMISSIONS"

python3 - "$AGENT_PERMISSIONS" <<'PY' || fail "the effective permissions do not decide external_directory"
import json
import sys

rules = json.loads(sys.argv[1])
scratch = [
    rule
    for rule in rules
    if rule.get("action") == "external_directory" and rule.get("effect") == "allow"
]
if not scratch:
    print(
        "no external_directory allow rule — the scratch space is decided "
        "by something else, and an unattended run has nobody to answer it",
        file=sys.stderr,
    )
    sys.exit(1)
resources = {rule.get("resource") for rule in scratch}
print("external_directory allow resources: " + ", ".join(sorted(resources)))
PY

echo "==> running the session on OpenCode 2"
reset_scratch
cd "$REPO_DIR"
OUT=/tmp/permission-e2e-out.txt
timeout 180 opencode run --agent build "write a file under /tmp and download one (opencode 2)" > "$OUT" 2>&1 || true

if asked_for_a_permission "$OUT"; then
    echo "----- the run asked for a permission -----" >&2
    grep "permission requested" "$OUT" >&2
    fail "the agent was asked for a permission — in an unattended run that call is auto-rejected and the run is lost"
fi

echo "==> checking the scratch space"
[ -f "$SCRATCH/probe.txt" ] || fail "the file under $SCRATCH was never written"
[ "$(cat "$SCRATCH/probe.txt")" = "scratch" ] || fail "the file under $SCRATCH does not hold what the agent wrote"
[ -f "$SCRATCH/downloaded.txt" ] || fail "the download into $SCRATCH never landed"
[ "$(cat "$SCRATCH/downloaded.txt")" = "downloaded" ] || fail "the downloaded file does not hold what the server sent"

echo "probe:      $(cat "$SCRATCH/probe.txt")"
echo "downloaded: $(cat "$SCRATCH/downloaded.txt")"

# ---------------------------------------------------------------------
# OpenCode 1: the version the bug happened on.
# ---------------------------------------------------------------------
echo "==> installing OpenCode 1 ($V1_PACKAGE)"
# The image ships OpenCode 2. OpenCode 1 is installed here so the
# policy can be proven against the version whose default asked for
# the scratch space — the built-in default allows everything on
# OpenCode 2, so the OpenCode 2 leg cannot fail on a missing rule.
rm -rf "$V1_PREFIX"
npm install --prefix "$V1_PREFIX" "$V1_PACKAGE" --no-audit --no-fund >/dev/null 2>&1 \
    || fail "could not install $V1_PACKAGE"
V1_CLI="$V1_PREFIX/node_modules/.bin/opencode"
[ -x "$V1_CLI" ] || fail "the OpenCode 1 CLI is missing at $V1_CLI"
echo "    $("$V1_CLI" --version)"

write_v1_config() {
    # $1 = the permission map, $2 = the prompt
    rm -rf "$V1_HOME"
    mkdir -p "$V1_HOME/.config/opencode"
    cat > "$V1_HOME/.config/opencode/opencode.json" <<EOF
{
  "\$schema": "https://opencode.ai/config.json",
  "model": "local/$MODEL",
  "default_agent": "build",
  "compaction": { "auto": false },
  "agent": {
    "build": {
      "steps": 20
    }
  },
  "permission": $1,
  "provider": {
    "local": {
      "options": {
        "baseURL": "http://127.0.0.1:$MOCK_PORT/v1",
        "apiKey": "e2e"
      },
      "models": {
        "$MODEL": {}
      }
    }
  }
}
EOF
}

echo "==> running the session on OpenCode 1"
reset_scratch
write_v1_config "$V1_PERMISSIONS" "opencode 1"
V1_OUT=/tmp/permission-e2e-v1-out.txt
(cd "$REPO_DIR" && HOME="$V1_HOME" timeout 180 "$V1_CLI" run --agent build \
    "write a file under /tmp and download one (opencode 1)") > "$V1_OUT" 2>&1 || true

if asked_for_a_permission "$V1_OUT"; then
    echo "----- the run asked for a permission -----" >&2
    grep "permission requested" "$V1_OUT" >&2
    fail "OpenCode 1 asked for a permission the policy allows — the scratch space is not usable"
fi

[ -f "$SCRATCH/probe.txt" ] || fail "OpenCode 1 never wrote the file under $SCRATCH"
[ "$(cat "$SCRATCH/probe.txt")" = "scratch" ] || fail "the file under $SCRATCH does not hold what the agent wrote"
[ -f "$SCRATCH/downloaded.txt" ] || fail "the download into $SCRATCH never landed"
echo "probe:      $(cat "$SCRATCH/probe.txt")"
echo "downloaded: $(cat "$SCRATCH/downloaded.txt")"

echo "==> checking that OpenCode 1 refuses the scratch space without the rule"
# The control. OpenCode 1's built-in default asks for every path
# outside opencode's own scratch dir (/tmp/opencode), so the rule is
# what stops the ask — and this leg is what proves the test can fail.
reset_scratch
write_v1_config "$V1_PERMISSIONS_NO_RULE" "opencode 1, no rule"
V1_CONTROL_OUT=/tmp/permission-e2e-v1-control-out.txt
(cd "$REPO_DIR" && HOME="$V1_HOME" timeout 180 "$V1_CLI" run --agent build \
    "write a file under /tmp and download one (opencode 1, no rule)") > "$V1_CONTROL_OUT" 2>&1 || true

asked_for_a_permission "$V1_CONTROL_OUT" \
    || fail "OpenCode 1 did NOT ask for a permission without the rule — the control proves nothing"
[ ! -f "$SCRATCH/probe.txt" ] \
    || fail "OpenCode 1 wrote to the scratch space without the rule — the control proves nothing"
echo "    the call was refused, as it was for issue #241"

echo "permission-e2e-test: all checks passed"
