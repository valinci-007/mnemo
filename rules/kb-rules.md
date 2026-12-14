## Shared knowledge base (Mnemo)

Every coding agent on this machine (Claude Code, Cursor, Codex, GitHub Copilot, Gemini CLI and others) shares one knowledge base at `{{KB_DIR}}`, so any agent can pick up a task exactly where another one stopped. The knowledge base is kept by **Mnemo**, a single-writer memory agent for coding tools (the `mnemo` MCP server): it does every read and write, one request at a time. Follow these rules in every project.

**Never edit, create or delete files under `{{KB_DIR}}` yourself.** Always go through Mnemo's tools:

| Tool | When |
|---|---|
| `kb_find_task` | First, on every task: search by the repo path you're in and keywords from the request |
| `kb_get_context` | A task matched: read its goal, status, decisions and recent log before doing anything else, then continue from its next steps |
| `kb_start_task` | Nothing matched and the work is more than a quick question: create the task with the goal in the user's words |
| `kb_checkpoint` | At every meaningful point (code changed, a step finished, before you stop): what you did, files, commands, result, and the next steps |
| `kb_add_decision` | You made a non-obvious choice: record it and why, so later agents don't undo it |
| `kb_list_tasks` | The user asks what's in progress |

- Write for an agent that has none of your chat history: exact file paths, commands, branch names, and the very next action.
- Pass your own name as `agent` (for example `claude-code`, `cursor`, `codex`, `copilot`, `gemini-cli`).
- When the task is finished, call `kb_checkpoint` with `state: done`.
- Never put secrets, tokens, passwords, API keys, connection strings or customer data into the knowledge base. Say where a secret lives, never its value. The server refuses text that looks like a secret.
- If Mnemo's tools are not available, tell the user the Mnemo server isn't connected. You may read the files in `{{KB_DIR}}` to get context, but do not write to them.
