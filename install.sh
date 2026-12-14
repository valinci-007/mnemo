#!/usr/bin/env bash
# Mnemo installer: a single-writer memory agent for your coding tools. One shared
# knowledge base, served by a small MCP server that does all reads and writes. Safe to re-run.
# Plain bash that also works with macOS's bash 3.2; needs python3 (3.8+).
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
MD_START="<!-- mnemo:start (managed by mnemo; re-run install.sh to update) -->"
MD_END="<!-- mnemo:end -->"
TOML_START="# mnemo:start (managed by mnemo; re-run install.sh to update)"
TOML_END="# mnemo:end"
STAMP="$(date +%Y%m%d-%H%M%S)"

KB_DIR="$HOME/kb"
WITH_HOOK=1
ALL_TOOLS=0
UNINSTALL=0
PROJECTS=()

usage() {
  cat <<'EOF'
Usage: bash install.sh [options]

  --kb-dir DIR     where the knowledge base lives (default: ~/kb)
  --project DIR    also add the rules to DIR/AGENTS.md and
                   DIR/.github/copilot-instructions.md; can be repeated
  --all            configure every supported tool, even ones not found
  --no-hook        skip the Claude Code Stop hook
  --uninstall      remove everything this installed (your ~/kb notes are kept)
  -h, --help       show this help
EOF
}

while [ $# -gt 0 ]; do
  case "$1" in
    --kb-dir)    KB_DIR="${2:?--kb-dir needs a path}"; shift 2 ;;
    --project)   PROJECTS+=("${2:?--project needs a path}"); shift 2 ;;
    --all)       ALL_TOOLS=1; shift ;;
    --no-hook)   WITH_HOOK=0; shift ;;
    --uninstall) UNINSTALL=1; shift ;;
    -h|--help)   usage; exit 0 ;;
    *) echo "Unknown option: $1" >&2; usage >&2; exit 1 ;;
  esac
done

PYTHON="$(command -v python3 || true)"
if [ -z "$PYTHON" ] || ! "$PYTHON" -c 'import sys; sys.exit(sys.version_info < (3, 8))'; then
  echo "Mnemo needs python3 3.8 or newer on PATH." >&2; exit 1
fi

[ "$UNINSTALL" = 1 ] || mkdir -p "$KB_DIR"
[ -d "$KB_DIR" ] && KB_DIR="$(cd "$KB_DIR" && pwd)"
case "$KB_DIR" in
  "$HOME"/*) KB_SHOW="~/${KB_DIR#"$HOME"/}" ;;
  *)         KB_SHOW="$KB_DIR" ;;
esac

if [ "$(uname)" = Darwin ]; then
  VSCODE_USER="$HOME/Library/Application Support/Code/User"
else
  VSCODE_USER="${XDG_CONFIG_HOME:-$HOME/.config}/Code/User"
fi

SERVER_DST="$HOME/.local/share/mnemo/mnemo_server.py"
HOOK_DST="$HOME/.claude/hooks/mnemo-stop.py"
CLAUDE_MD="$HOME/.claude/CLAUDE.md"
CLAUDE_JSON="$HOME/.claude.json"
CLAUDE_SETTINGS="$HOME/.claude/settings.json"
CURSOR_MCP="$HOME/.cursor/mcp.json"
CODEX_MD="$HOME/.codex/AGENTS.md"
CODEX_TOML="$HOME/.codex/config.toml"
GEMINI_MD="$HOME/.gemini/GEMINI.md"
GEMINI_SETTINGS="$HOME/.gemini/settings.json"
VSCODE_MCP="$VSCODE_USER/mcp.json"
VSCODE_RULES="$VSCODE_USER/prompts/mnemo.instructions.md"

CHANGED=()
note() { printf '  %s\n' "$*"; }
render_rules() { sed "s|{{KB_DIR}}|$KB_SHOW|g" "$REPO_DIR/rules/kb-rules.md"; }

# Replace a file only if its content changes; back up the old one first.
write_if_changed() {  # $1 target, $2 file with new content
  if [ -f "$1" ] && cmp -s "$1" "$2"; then rm -f "$2"; return 0; fi
  if [ -f "$1" ]; then
    cp -p "$1" "$1.mnemo-backup-$STAMP"; note "backup: $1.mnemo-backup-$STAMP"
  fi
  mkdir -p "$(dirname "$1")"
  mv "$2" "$1"
  CHANGED+=("$1")
}

remove_file() {
  if [ -f "$1" ]; then rm -f "$1"; CHANGED+=("$1 (removed)"); fi
}

# Print a file without our marked block and without trailing blank lines.
strip_block() {  # $1 file, $2 start mark, $3 end mark
  awk -v s="$2" -v e="$3" '
    $0 == s { skip = 1; next }
    $0 == e { skip = 0; next }
    !skip   { lines[++n] = $0 }
    END {
      while (n > 0 && lines[n] ~ /^[[:space:]]*$/) n--
      for (i = 1; i <= n; i++) print lines[i]
    }' "$1"
}

upsert_block() {  # $1 file, $2 start, $3 end, $4 command that prints the block body
  local tmp; tmp="$(mktemp)"
  if [ -f "$1" ]; then
    strip_block "$1" "$2" "$3" > "$tmp"
    if [ -s "$tmp" ]; then echo >> "$tmp"; fi
  fi
  { echo "$2"; $4; echo "$3"; } >> "$tmp"
  write_if_changed "$1" "$tmp"
}

remove_block() {  # $1 file, $2 start, $3 end
  local tmp
  [ -f "$1" ] && grep -qF "$2" "$1" || return 0
  tmp="$(mktemp)"
  strip_block "$1" "$2" "$3" > "$tmp"
  if [ -s "$tmp" ]; then write_if_changed "$1" "$tmp"; else rm -f "$tmp"; remove_file "$1"; fi
}

codex_toml() {
  printf '[mcp_servers.mnemo]\ncommand = "%s"\nargs = ["%s"]\nenv = { MNEMO_KB_DIR = "%s" }\n' \
    "$PYTHON" "$SERVER_DST" "$KB_DIR"
}

vscode_rules() {
  printf -- '---\napplyTo: "**"\ndescription: "Shared knowledge base rules (Mnemo)"\n---\n\n'
  render_rules
}

# Add or remove one entry in a JSON config without touching anything else in it.
json_edit() {  # $1 add|remove, $2 file, $3 dotted key of the servers map, $4 name, $5 entry JSON
  local tmp
  if [ "$1" = remove ] && [ ! -f "$2" ]; then return 0; fi
  tmp="$(mktemp)"
  if ! "$PYTHON" - "$@" > "$tmp" <<'PY'
import json, os, sys
action, path, keypath, name = sys.argv[1:5]
value = json.loads(sys.argv[5]) if action == "add" else None
data = {}
if os.path.exists(path):
    with open(path) as f:
        text = f.read().strip()
    data = json.loads(text) if text else {}
node, parents = data, []
for key in keypath.split("."):
    parents.append((node, key))
    node = node.setdefault(key, {})
if action == "add":
    node[name] = value
else:
    node.pop(name, None)
    for parent, key in reversed(parents):   # drop maps we left empty
        if parent[key] == {}:
            del parent[key]
print(json.dumps(data, indent=2))
PY
  then
    rm -f "$tmp"; note "skipped $2: not valid JSON, left unchanged"; return 0
  fi
  write_if_changed "$2" "$tmp"
}

# The Claude Code Stop hook lives in a list in settings.json, so it has its own editor.
claude_hook() {  # $1 add|remove
  local tmp
  if [ "$1" = remove ] && [ ! -f "$CLAUDE_SETTINGS" ]; then return 0; fi
  tmp="$(mktemp)"
  if ! "$PYTHON" - "$1" "$CLAUDE_SETTINGS" "$PYTHON" "$HOOK_DST" "$KB_DIR" > "$tmp" <<'PY'
import json, os, sys
action, path, python, hook, kb = sys.argv[1:6]
data = {}
if os.path.exists(path):
    with open(path) as f:
        text = f.read().strip()
    data = json.loads(text) if text else {}
hooks = data.setdefault("hooks", {})
groups = [g for g in hooks.get("Stop", [])
          if not any("mnemo-stop" in h.get("command", "") for h in g.get("hooks", []))]
if action == "add":
    cmd = 'MNEMO_KB_DIR="%s" "%s" "%s"' % (kb, python, hook)
    groups.append({"hooks": [{"type": "command", "command": cmd, "timeout": 10}]})
if groups:
    hooks["Stop"] = groups
else:
    hooks.pop("Stop", None)
if not hooks:
    data.pop("hooks", None)
print(json.dumps(data, indent=2))
PY
  then
    rm -f "$tmp"; note "skipped Stop hook: $CLAUDE_SETTINGS is not valid JSON"; return 0
  fi
  write_if_changed "$CLAUDE_SETTINGS" "$tmp"
}

server_json() {  # $1 optional extra fields, e.g. '"type": "stdio", '
  printf '{%s"command": "%s", "args": ["%s"], "env": {"MNEMO_KB_DIR": "%s"}}' \
    "${1:-}" "$PYTHON" "$SERVER_DST" "$KB_DIR"
}

# Claude Code: use its CLI when present (user scope), since it owns ~/.claude.json; otherwise edit the file.
claude_mcp() {  # $1 add|remove
  if command -v claude >/dev/null 2>&1; then
    if [ "$1" = add ]; then
      if claude mcp get mnemo 2>/dev/null | grep -qF "$SERVER_DST"; then return 0; fi
      claude mcp remove --scope user mnemo >/dev/null 2>&1 || true
      claude mcp add-json --scope user mnemo "$(server_json '"type": "stdio", ')" >/dev/null
      CHANGED+=("Claude Code MCP server (claude mcp add-json)")
    elif claude mcp remove --scope user mnemo >/dev/null 2>&1; then
      CHANGED+=("Claude Code MCP server (removed)")
    fi
  else
    json_edit "$1" "$CLAUDE_JSON" mcpServers mnemo "$(server_json)"
  fi
}

found() {  # $1 config dir, $2 cli name
  [ "$ALL_TOOLS" = 1 ] || [ -d "$1" ] || command -v "$2" >/dev/null 2>&1
}

report() {
  if [ ${#CHANGED[@]} -eq 0 ]; then echo "Already up to date."; return 0; fi
  for c in "${CHANGED[@]}"; do note "changed: $c"; done
}

# ------------------------------------------------------------------ uninstall
if [ "$UNINSTALL" = 1 ]; then
  echo "Uninstalling Mnemo"
  remove_block "$CLAUDE_MD" "$MD_START" "$MD_END"
  remove_block "$CODEX_MD" "$MD_START" "$MD_END"
  remove_block "$GEMINI_MD" "$MD_START" "$MD_END"
  remove_block "$CODEX_TOML" "$TOML_START" "$TOML_END"
  for p in ${PROJECTS[@]+"${PROJECTS[@]}"}; do
    remove_block "$p/AGENTS.md" "$MD_START" "$MD_END"
    remove_block "$p/.github/copilot-instructions.md" "$MD_START" "$MD_END"
  done
  claude_mcp remove
  json_edit remove "$CURSOR_MCP" mcpServers mnemo
  json_edit remove "$GEMINI_SETTINGS" mcpServers mnemo
  json_edit remove "$VSCODE_MCP" servers mnemo
  claude_hook remove
  remove_file "$VSCODE_RULES"
  remove_file "$HOOK_DST"
  remove_file "$SERVER_DST"
  report
  echo "Your notes in $KB_DIR were kept. Delete that folder yourself if you no longer want them."
  exit 0
fi

# -------------------------------------------------------------------- install
echo "Installing Mnemo (knowledge base: $KB_SHOW)"

# 1. The knowledge base agent (MCP server) and a README in the knowledge base.
tmp="$(mktemp)"; cp "$REPO_DIR/server/mnemo_server.py" "$tmp"; write_if_changed "$SERVER_DST" "$tmp"
tmp="$(mktemp)"
{ echo "<!-- Generated by Mnemo's install.sh. Agents: never edit this folder directly; use Mnemo's MCP tools. -->"
  echo; render_rules; } > "$tmp"
write_if_changed "$KB_DIR/README.md" "$tmp"

# 2. Each tool: register the MCP server and add the rules where it reads them.
if found "$HOME/.claude" claude; then
  claude_mcp add
  upsert_block "$CLAUDE_MD" "$MD_START" "$MD_END" render_rules
  if [ "$WITH_HOOK" = 1 ]; then
    tmp="$(mktemp)"; cp "$REPO_DIR/hooks/claude-stop-hook.py" "$tmp"; write_if_changed "$HOOK_DST" "$tmp"
    claude_hook add
  fi
else note "skipped Claude Code (not found)"; fi

CURSOR_TODO=0
if found "$HOME/.cursor" cursor; then
  json_edit add "$CURSOR_MCP" mcpServers mnemo "$(server_json)"
  tmp="$(mktemp)"; render_rules > "$tmp"; write_if_changed "$KB_DIR/CURSOR_USER_RULES.md" "$tmp"
  CURSOR_TODO=1
else note "skipped Cursor (not found)"; fi

if found "$HOME/.codex" codex; then
  upsert_block "$CODEX_TOML" "$TOML_START" "$TOML_END" codex_toml
  upsert_block "$CODEX_MD" "$MD_START" "$MD_END" render_rules
else note "skipped Codex (not found)"; fi

if found "$VSCODE_USER" code; then
  json_edit add "$VSCODE_MCP" servers mnemo "$(server_json '"type": "stdio", ')"
  tmp="$(mktemp)"; vscode_rules > "$tmp"; write_if_changed "$VSCODE_RULES" "$tmp"
else note "skipped VS Code / GitHub Copilot (not found)"; fi

if found "$HOME/.gemini" gemini; then
  json_edit add "$GEMINI_SETTINGS" mcpServers mnemo "$(server_json)"
  upsert_block "$GEMINI_MD" "$MD_START" "$MD_END" render_rules
else note "skipped Gemini CLI (not found)"; fi

for p in ${PROJECTS[@]+"${PROJECTS[@]}"}; do
  [ -d "$p" ] || { echo "Project folder not found: $p" >&2; exit 1; }
  upsert_block "$p/AGENTS.md" "$MD_START" "$MD_END" render_rules
  upsert_block "$p/.github/copilot-instructions.md" "$MD_START" "$MD_END" render_rules
done

report

if [ "$CURSOR_TODO" = 1 ]; then
  cat <<EOF

One manual step for Cursor (User Rules can't be set from a file):
  Cursor Settings > Rules > User Rules, paste the contents of $KB_SHOW/CURSOR_USER_RULES.md
  (macOS: pbcopy < "$KB_DIR/CURSOR_USER_RULES.md" copies it)
EOF
fi
echo
echo "Restart open agent sessions so they load the Mnemo server and rules."
echo "VS Code: Copilot uses MCP tools in Agent mode; allow the Mnemo server when VS Code asks."
