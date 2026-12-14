#!/usr/bin/env bash
# Runs install.sh against a throwaway HOME and checks every tool's config.
set -euo pipefail
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PY="$(command -v python3)"
export HOME; HOME="$(mktemp -d)"
trap 'rm -rf "$HOME"' EXIT
# A PATH with python3 and no agent CLIs, so nothing real is touched.
mkdir -p "$HOME/bin"; ln -s "$PY" "$HOME/bin/python3"
export PATH="$HOME/bin:/usr/bin:/bin"
unset XDG_CONFIG_HOME
if [ "$(uname)" = Darwin ]; then VSC="$HOME/Library/Application Support/Code/User"; else VSC="$HOME/.config/Code/User"; fi

PASS=0
check() { local msg="$1"; shift; if "$@"; then PASS=$((PASS + 1)); echo "ok   $msg"; else echo "FAIL $msg"; exit 1; fi; }
has() { grep -qF -- "$1" "$2"; }
lacks() { ! grep -qF -- "$1" "$2"; }
jget() { python3 -c 'import json,sys
d = json.load(open(sys.argv[1]))
for k in sys.argv[2].split("."): d = d[k]
print(d)' "$1" "$2"; }
sums() { find "$HOME" -type f ! -name '*.mnemo-backup-*' ! -path "$HOME/kb/.agent/*" ! -name out.txt -exec cksum {} + | sort; }
has_backup() { compgen -G "$1.mnemo-backup-*" > /dev/null; }
valid_toml() { python3 - "$1" "$2" <<'PY'
import sys
try:
    import tomllib
except ImportError:  # Python < 3.11: nothing to check with
    sys.exit(0)
with open(sys.argv[1], "rb") as f:
    data = tomllib.load(f)
sys.exit(data["mcp_servers"]["mnemo"]["args"] != [sys.argv[2]])
PY
}

# Pretend Claude Code, Cursor, Codex and VS Code are installed, each with the user's own config.
mkdir -p "$HOME/.claude" "$HOME/.cursor" "$HOME/.codex" "$VSC" "$HOME/work/repo"
printf '# My rules\n\nAlways use tabs.\n' > "$HOME/.claude/CLAUDE.md"
cp "$HOME/.claude/CLAUDE.md" "$HOME/orig-claude.md"
echo '{"theme":"dark","mcpServers":{"github":{"command":"gh-mcp"}}}' > "$HOME/.claude.json"
echo '{"hooks":{"Stop":[{"hooks":[{"type":"command","command":"echo mine"}]}]}}' > "$HOME/.claude/settings.json"
echo '{"mcpServers":{"other":{"command":"other-mcp"}}}' > "$HOME/.cursor/mcp.json"
printf 'model = "o3"\n' > "$HOME/.codex/config.toml"
cp "$HOME/.codex/config.toml" "$HOME/orig-config.toml"
echo '{"servers":{"other":{"type":"stdio","command":"x"}}}' > "$VSC/mcp.json"

echo "== install"
bash "$REPO/install.sh" --project "$HOME/work/repo" > "$HOME/out.txt"
SERVER="$HOME/.local/share/mnemo/mnemo_server.py"
check "server installed"                 test -f "$SERVER"
check "kb README written"                has "Never edit, create or delete files" "$HOME/kb/README.md"
check "Claude: user text kept"           has "Always use tabs." "$HOME/.claude/CLAUDE.md"
check "Claude: rules added"              has "mnemo:start" "$HOME/.claude/CLAUDE.md"
check "Claude: CLAUDE.md backed up"      has_backup "$HOME/.claude/CLAUDE.md"
check "Claude: MCP server registered"    test "$(jget "$HOME/.claude.json" mcpServers.mnemo.args)" = "['$SERVER']"
check "Claude: other MCP server kept"    test "$(jget "$HOME/.claude.json" mcpServers.github.command)" = gh-mcp
check "Claude: other settings kept"      test "$(jget "$HOME/.claude.json" theme)" = dark
check "Claude: Stop hook added"          has "mnemo-stop.py" "$HOME/.claude/settings.json"
check "Claude: user hook kept"           has '"echo mine"' "$HOME/.claude/settings.json"
check "Cursor: MCP server registered"    test "$(jget "$HOME/.cursor/mcp.json" mcpServers.mnemo.env.MNEMO_KB_DIR)" = "$HOME/kb"
check "Cursor: other server kept"        test "$(jget "$HOME/.cursor/mcp.json" mcpServers.other.command)" = other-mcp
check "Cursor: paste file written"       has "kb_checkpoint" "$HOME/kb/CURSOR_USER_RULES.md"
check "Cursor: paste step printed"       has "User Rules" "$HOME/out.txt"
check "Codex: MCP server registered"     has "[mcp_servers.mnemo]" "$HOME/.codex/config.toml"
check "Codex: config is valid TOML"      valid_toml "$HOME/.codex/config.toml" "$SERVER"
check "Codex: user config kept"          has 'model = "o3"' "$HOME/.codex/config.toml"
check "Codex: rules added"               has "mnemo:start" "$HOME/.codex/AGENTS.md"
check "Copilot: MCP server registered"   test "$(jget "$VSC/mcp.json" servers.mnemo.type)" = stdio
check "Copilot: other server kept"       test "$(jget "$VSC/mcp.json" servers.other.command)" = x
check "Copilot: user instructions file"  has 'applyTo: "**"' "$VSC/prompts/mnemo.instructions.md"
check "Project: AGENTS.md"               has "mnemo:start" "$HOME/work/repo/AGENTS.md"
check "Project: copilot-instructions.md" has "mnemo:start" "$HOME/work/repo/.github/copilot-instructions.md"
check "Gemini skipped (not installed)"   test ! -e "$HOME/.gemini"

echo "== the registered server answers"
reply="$(printf '%s\n' '{"jsonrpc":"2.0","id":1,"method":"tools/list"}' | MNEMO_KB_DIR="$HOME/kb" python3 "$SERVER")"
check "tools/list works"                 grep -q kb_checkpoint <<< "$reply"

echo "== re-run is a no-op"
before="$(sums)"
bash "$REPO/install.sh" --project "$HOME/work/repo" > "$HOME/out.txt"
check "reports up to date"               has "Already up to date" "$HOME/out.txt"
check "no file changed"                  test "$before" = "$(sums)"
check "one rules block"                  test "$(grep -c 'mnemo:start' "$HOME/.claude/CLAUDE.md")" = 1
check "one Codex server block"           test "$(grep -c 'mcp_servers.mnemo' "$HOME/.codex/config.toml")" = 1
check "one Stop hook"                    test "$(grep -c 'mnemo-stop' "$HOME/.claude/settings.json")" = 1

echo "== Stop hook"
HOOK="$HOME/.claude/hooks/mnemo-stop.py"
T="$HOME/transcript.jsonl"
prompt='{"type":"user","message":{"content":"fix the bug"}}'
edit='{"type":"assistant","message":{"content":[{"type":"tool_use","name":"Edit","input":{"file_path":"/w/app.py"}}]}}'
ckpt='{"type":"assistant","message":{"content":[{"type":"tool_use","name":"mcp__mnemo__kb_checkpoint","input":{}}]}}'
run_hook() { python3 "$HOOK" <<< "{\"stop_hook_active\":$1,\"transcript_path\":\"$T\"}"; }
printf '%s\n%s\n' "$prompt" "$edit" > "$T"
check "nudges after a code edit"         grep -q '"block"' <<< "$(run_hook false)"
check "never loops (stop_hook_active)"   test -z "$(run_hook true)"
printf '%s\n%s\n%s\n' "$prompt" "$edit" "$ckpt" > "$T"
check "quiet after kb_checkpoint"        test -z "$(run_hook false)"
printf '%s\n%s\n%s\n' "$prompt" "$edit" "$prompt" > "$T"
check "only judges the current turn"     test -z "$(run_hook false)"
check "bad input never blocks"           test -z "$(echo 'not json' | python3 "$HOOK")"

echo "== uninstall"
bash "$REPO/install.sh" --uninstall --project "$HOME/work/repo" > /dev/null
check "CLAUDE.md restored"               cmp -s "$HOME/.claude/CLAUDE.md" "$HOME/orig-claude.md"
check "Codex config restored"            cmp -s "$HOME/.codex/config.toml" "$HOME/orig-config.toml"
check "Codex AGENTS.md removed"          test ! -e "$HOME/.codex/AGENTS.md"
check "Claude MCP entry removed"         lacks "mnemo" "$HOME/.claude.json"
check "Claude other MCP server kept"     has "gh-mcp" "$HOME/.claude.json"
check "Cursor entry removed"             lacks "mnemo" "$HOME/.cursor/mcp.json"
check "VS Code entry removed"            lacks "mnemo" "$VSC/mcp.json"
check "Copilot instructions removed"     test ! -e "$VSC/prompts/mnemo.instructions.md"
check "project files removed"            test ! -e "$HOME/work/repo/AGENTS.md" -a ! -e "$HOME/work/repo/.github/copilot-instructions.md"
check "Stop hook removed"                lacks "mnemo-stop" "$HOME/.claude/settings.json"
check "user hook kept"                   has '"echo mine"' "$HOME/.claude/settings.json"
check "server removed"                   test ! -e "$SERVER"
check "kb notes kept"                    test -f "$HOME/kb/README.md"

echo "All $PASS installer checks passed."
