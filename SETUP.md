# Setup instructions for a coding agent

You are a coding agent (Claude Code, Cursor, Codex, Copilot or similar) and the user gave you this repository's link and asked you to set it up on their machine. Follow these steps in order. Do not skip the confirmation in step 2.

## 1. Get the code

Clone into a stable location outside other projects, because the installer copies the server from here and you may re-run it later:

```bash
git clone <this repo's URL> ~/.mnemo-src
cd ~/.mnemo-src
```

If `~/.mnemo-src` already exists, run `git -C ~/.mnemo-src pull` instead. Check that `python3 --version` is 3.8 or newer.

## 2. Tell the user what will change, and get their OK

Before running the installer, tell the user in a few lines that it will, only for the tools it finds:

- create `~/kb/` (the shared knowledge base) and copy Mnemo, the knowledge base agent (an MCP server), to `~/.local/share/mnemo/`;
- register that server (Mnemo, the knowledge base agent) with Claude Code, Cursor (`~/.cursor/mcp.json`), Codex (`~/.codex/config.toml`), VS Code / Copilot (user `mcp.json`) and Gemini CLI;
- add a rules block between `mnemo:start` and `mnemo:end` markers to each tool's global instructions file, and a Claude Code Stop hook (skip with `--no-hook`);
- back up every file before changing it and leave everything else in it untouched.

Ask whether they want a different knowledge base folder (`--kb-dir`) or the rules added to specific repos (`--project <path>`, writes `AGENTS.md` and `.github/copilot-instructions.md`). Wait for their answer.

## 3. Test, then install

```bash
python3 tests/test_server.py && bash tests/test_install.sh   # throwaway folders only
bash install.sh                                               # add the options they chose
```

The installer is safe to run more than once.

## 4. Manual steps to pass on

- **Cursor:** User Rules live in Cursor's settings, not a file. Show the user `~/kb/CURSOR_USER_RULES.md` (on macOS, `pbcopy < ~/kb/CURSOR_USER_RULES.md` copies it) and tell them to paste it into Cursor Settings > Rules > User Rules.
- **VS Code:** Copilot uses MCP tools in Agent mode. VS Code may ask the user to trust or start the Mnemo server the first time.
- **All tools:** restart sessions that were already open.
- **Optional request logging:** only if the user asks for it, tell them to put their Langfuse keys in `~/.config/mnemo/langfuse.env` themselves (see the README). Never write their keys anywhere yourself.

## 5. Check it works

In a new session, call the `kb_list_tasks` tool (from the Mnemo server). An empty list is fine. Then report every file the installer listed as changed, the backups it made, and any manual step still to do.

## Uninstall

```bash
bash ~/.mnemo-src/install.sh --uninstall
```

This removes the server, its registrations, the rules blocks and the hook. Notes in `~/kb/` are kept.
