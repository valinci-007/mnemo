# Mnemo

**A single-writer memory agent for your coding tools.** One shared knowledge base for Claude Code, Cursor, Codex, GitHub Copilot and Gemini CLI, kept by one agent, so any of them can pick up a task where another stopped.

*Mnemo, from the Greek word for memory.*

Claude Code hits its usage limit halfway through a task. You switch to Cursor or Copilot, and it starts from zero: it doesn't know the goal, what's done, what was tried, or why a choice was made. With Mnemo, every coding tool asks one small agent to find the task, read where it stands and record progress, so the next tool continues exactly where the last one stopped.

- **No coding tool writes the knowledge base directly.** Every request goes to Mnemo, which applies writes one at a time, in order.
- **Nothing to keep running.** Each tool starts Mnemo on demand as an MCP server over stdio. No daemon, no port, no database.
- **Plain markdown storage** in `~/kb/`, outside every repo, readable by you at any time.
- **Zero dependencies:** one Python file using only the standard library.
- **Optional request logging** to Langfuse, off unless you add keys.

## Architecture

```mermaid
flowchart LR
    subgraph Tools["Coding tools (each starts its own Mnemo process)"]
        CC[Claude Code]
        CU[Cursor]
        CX[Codex]
        CP[GitHub Copilot<br/>in VS Code]
        GM[Gemini CLI]
    end
    subgraph Mnemo["Mnemo: single-writer knowledge base agent (MCP server)"]
        direction TB
        V[validate<br/>task exists, no secrets] --> L{{exclusive file lock}}
        L --> Q[(write queue<br/>journal.jsonl)]
        Q --> A[apply queued writes<br/>in order]
        R[reads<br/>shared lock]
    end
    CC & CU & CX & CP & GM -- "MCP over stdio" --> V
    CC & CU & CX & CP & GM -. "find / get context" .-> R
    A --> KB["~/kb/&lt;date&gt;-&lt;task&gt;/<br/>task.md · status.md<br/>decisions.md · log.md"]
    R --> KB
    Mnemo -. "optional: one trace per request" .-> LF[(Langfuse)]
```

### Components

| Component | File | Role |
|---|---|---|
| Mnemo server | `server/mnemo_server.py` | The only reader and writer of `~/kb`. Speaks MCP (JSON-RPC over stdio) and exposes six tools |
| Rules | `rules/kb-rules.md` | One rule set, copied into every tool's global instructions: use Mnemo's tools, never edit `~/kb` yourself |
| Installer | `install.sh` | Registers Mnemo with each tool, adds the rules, adds the Claude Code hook; also updates and uninstalls |
| Stop hook | `hooks/claude-stop-hook.py` | Optional. Reminds Claude Code to record a checkpoint if a turn edited files without one |

### How a task flows between tools

1. On every task, the coding tool calls `kb_find_task` with the repo it's in and keywords from the request.
2. If a task matches, `kb_get_context` returns its goal, current status, decisions and recent log, and the tool continues from the next step. If nothing matches, `kb_start_task` creates one.
3. At each meaningful point (code changed, a step finished, about to stop) the tool calls `kb_checkpoint` with what it did, the files and commands, and the next steps, written for an agent with none of its chat history. Non-obvious choices go in with `kb_add_decision`.
4. When another tool takes over, step 1 finds the same task and step 2 hands it the whole picture.

### Tools

| Tool | What it does |
|---|---|
| `kb_find_task` | Finds tasks by repo path and keywords (active ones by default) |
| `kb_get_context` | Goal, current status, decisions and the last N log entries of a task |
| `kb_start_task` | Creates `~/kb/<date>-<slug>/` with all four files |
| `kb_checkpoint` | Appends a log entry and updates status: done items accumulate; next steps, in-progress items and blockers are replaced; state can be set to `blocked` or `done` |
| `kb_add_decision` | Records a decision and the reason, so later agents don't undo it |
| `kb_list_tasks` | Lists tasks, newest first |

### The write path

Each coding tool starts its own copy of Mnemo, so several processes can write at the same moment (Claude Code in a terminal, Copilot in VS Code, Codex in another terminal). Every write goes through the same short critical section:

1. **Validate**, outside the lock: the task id is well formed and exists, and the text doesn't look like a secret (private keys, AWS, GitHub, Slack and Google keys, API keys, `password=...`, connection strings with passwords). Refused text is never written anywhere.
2. **Lock**: take an exclusive `flock` on `~/kb/.agent/lock`. The operating system makes other writers wait their turn.
3. **Enqueue**: append the request to `~/kb/.agent/journal.jsonl`.
4. **Apply**: apply every request after the saved cursor (a byte offset), oldest first, and advance the cursor after each one.
5. **Unlock.**

Writes are therefore serialized across all processes. A request left in the queue by a process that crashed is applied by the next writer. Reads take a shared lock, and files are replaced atomically, so a reader never sees a half-written file. The journal doubles as an audit trail of every change.

### Storage layout

```
~/kb/
├── README.md                     the rules, for humans
├── CURSOR_USER_RULES.md          the rules, ready to paste into Cursor
├── .agent/
│   ├── lock                      the write lock
│   ├── journal.jsonl             the write queue, append-only
│   └── cursor                    how far the queue has been applied
└── 2026-12-14-fix-login-bug/     one folder per task: <date>-<slug>
    ├── task.md                   goal in the user's words, repo, paths, scope, "done when"
    ├── status.md                 state, branch, done, in progress, ordered next steps, blockers
    ├── decisions.md              dated decisions and why
    └── log.md                    append-only, one entry per checkpoint: agent, files, commands, result
```

`status.md` is kept current, not a history; history lives in `log.md`.

## Request logging with Langfuse (optional)

Mnemo can send one trace per request to [Langfuse](https://langfuse.com), so you can see every request in one place: which tool sent it (MCP client name and version), which agent, the operation, the task, how long it took, and whether it failed. Inputs and outputs are included by default; set `MNEMO_TRACE_CONTENT=0` to send metadata only.

It is **off unless keys are set**, and Mnemo works the same without a Langfuse account. To turn it on, create `~/.config/mnemo/langfuse.env` (editors like Cursor and VS Code start MCP servers without your shell's environment, so a file is the reliable place):

```bash
LANGFUSE_PUBLIC_KEY=pk-lf-...
LANGFUSE_SECRET_KEY=sk-lf-...
LANGFUSE_HOST=https://cloud.langfuse.com   # or your self-hosted Langfuse URL
# MNEMO_TRACE_CONTENT=0                    # metadata only, no request text
```

Environment variables with the same names override the file. It works with self-hosted Langfuse or Langfuse Cloud's free tier.

Good to know:

- **It only sees Mnemo's own requests**, not the coding tools' own model calls. Mnemo makes no model calls today, so there are no model, token or cost figures yet. The server already records them (`Tracer.generation`) for any future opt-in feature that calls a model.
- Traces go to Langfuse's OpenTelemetry endpoint (`/api/public/otel/v1/traces`) after Mnemo has replied, with a 3-second timeout. If Langfuse is unreachable, Mnemo writes a line to stderr and carries on.
- A request refused as a possible secret is logged without its text.
- With Langfuse Cloud, request text leaves your machine. On a work laptop, prefer self-hosted Langfuse or `MNEMO_TRACE_CONTENT=0`.

## Design decisions

**A knowledge base, not a handoff.** Work doesn't move between tools in one direction at fixed moments. Any tool, at any time, should be able to look up a task and add to it, so the core is a shared, searchable record per task rather than a note passed from one agent to the next.

**A single-writer agent instead of every model editing files.** When each model edits markdown directly, two tools can overwrite each other, formats drift, and nothing checks for secrets. With Mnemo as the only writer, every change goes through the same validation, the same format, and one ordered queue.

**MCP over stdio, so nothing has to stay running.** Every supported tool can start an MCP server on demand, which means no daemon to keep alive, no port, and nothing to restart after a reboot. The trade-off is several Mnemo processes at once, which the write path handles.

**A file lock plus a write queue, not a database or a server.** `flock` gives cross-process mutual exclusion on macOS and Linux with no dependencies; the append-only journal gives ordering, crash recovery and an audit trail. A database would add an install and hide the notes from you.

**Plain markdown files as storage.** You can read the notes in any editor, grep them and back them up, and they stay useful even without Mnemo. They live in `~/kb/`, outside every repo, so they never end up in a commit.

**Deterministic by design.** Mnemo makes no model calls: no API keys, no cost, no latency per request, and the same input always gives the same result. Search is simple scoring on repo path and keywords, which is enough for a personal knowledge base.

**Global instruction files per tool, plus a Claude Code Stop hook with a loop guard.** Each tool reads its own global rules file, so the rules are written once (`rules/kb-rules.md`) and copied into each between markers. Cursor keeps User Rules in its settings, so the installer prints them for you to paste. The Stop hook only nudges when a turn used Claude Code's file-editing tools without a checkpoint; it lets the turn end when `stop_hook_active` is set, so it can never loop, and any error in it also lets the turn end.

**An idempotent installer that backs up and appends.** It only adds a marked block or one named entry, keeps your own text, MCP servers and hooks, backs up every file before changing it, reports "Already up to date" on a second run, and `--uninstall` removes exactly what it added. For Claude Code it uses `claude mcp add-json` when the CLI is installed, because Claude Code owns `~/.claude.json`.

**The name Mnemo.** From the Greek word for memory: short, and it says what the agent is for.

**Staying minimal: no evals yet.** The first version does one job well. Evals of how accurately a new agent resumes a task are listed under possible next steps.

**Langfuse logging is optional and off without keys.** Logging is useful for seeing every request, but it must not be a requirement or a dependency: it uses only the standard library, sends after the reply so it never slows a tool down, and only ever sees Mnemo's own requests.

## Supported tools

| Tool | Mnemo registered in | Rules added to |
|---|---|---|
| Claude Code | `claude mcp add-json --scope user` (or `~/.claude.json`) | `~/.claude/CLAUDE.md` + Stop hook in `~/.claude/settings.json` |
| Cursor | `~/.cursor/mcp.json` | Printed for you to paste into Settings > Rules > User Rules |
| Codex CLI | `~/.codex/config.toml` | `~/.codex/AGENTS.md` |
| GitHub Copilot (VS Code) | VS Code user `mcp.json` | VS Code user `prompts/mnemo.instructions.md` (`applyTo: "**"`) |
| Gemini CLI | `~/.gemini/settings.json` | `~/.gemini/GEMINI.md` |
| Any repo | | `--project <repo>` writes `AGENTS.md` and `.github/copilot-instructions.md` |

The installer only configures tools it finds (use `--all` for all of them). In VS Code, Copilot uses MCP tools in Agent mode.

## Quick start

### Install with your coding agent (one prompt)

Paste this into Claude Code, Cursor, Codex, Copilot or Gemini CLI. Run it once, in any one tool; it sets Mnemo up for every supported tool on the machine.

```
Set up Mnemo, an MCP server, on this machine from https://github.com/valinci-007/mnemo.
Clone it to ~/.mnemo-src and follow SETUP.md in that repo step by step.
Set it up for every coding tool installed here (Claude Code, Cursor, Codex,
VS Code Copilot, Gemini CLI): register the MCP server and add the rules to each one.
If a tool I use isn't detected, tell me and offer the --all option.
Before running install.sh, list exactly which files it will change and wait for my OK.
Run the tests first, then the installer. Then call kb_list_tasks to check it works,
and tell me every file changed, the backups made, and any manual step left for me,
such as pasting the Cursor User Rules.
```

Afterwards, restart any coding tools that were already open. The installer is bash, so on Windows use WSL or Git Bash.

```bash
git clone https://github.com/valinci-007/mnemo ~/.mnemo-src
bash ~/.mnemo-src/install.sh
```

Then paste `~/kb/CURSOR_USER_RULES.md` into Cursor's User Rules if you use Cursor, and restart any open agent sessions.

Or hand this repo's link to a coding agent and ask it to set it up: [SETUP.md](SETUP.md) is written for that.

### Options

```
--kb-dir DIR     where the knowledge base lives (default: ~/kb)
--project DIR    also add the rules to DIR/AGENTS.md and DIR/.github/copilot-instructions.md
--all            configure every supported tool, even ones not found
--no-hook        skip the Claude Code Stop hook
--uninstall      remove everything it installed (your notes in ~/kb are kept)
```

Needs bash and python3 3.8+, on macOS or Linux. Windows is not supported (Mnemo uses `fcntl.flock`).

## Tests

```bash
python3 tests/test_server.py     # MCP protocol, tools, secret guard, 6 concurrent writers,
                                 # crash recovery, Langfuse logging on, off and metadata-only
bash tests/test_install.sh       # installer against a throwaway HOME: every tool, re-run, hook, uninstall
```

The Langfuse tests use a local fake endpoint, so no account or network is needed.

**Tested on Linux only so far.** The installer is written for macOS's bash 3.2 and the macOS paths are in place, but it hasn't been run on a Mac yet.

### Known limits

- If a process crashes after applying a queued write but before saving the cursor, that one write is applied again by the next writer (for example, a duplicate log entry).
- The Stop hook sees edits made with Claude Code's file-editing tools, not files changed through shell commands.

## Possible next steps

- Evals that measure how accurately a new agent resumes a task from Mnemo's context.
- An opt-in step that uses a model to summarize a long log into `status.md` (it would show up in Langfuse with model, tokens and cost).

## Repo layout

```
mnemo/
├── server/mnemo_server.py      Mnemo, the knowledge base agent (MCP server, stdlib only)
├── rules/kb-rules.md           the rules every tool gets, single source
├── hooks/claude-stop-hook.py   optional Claude Code Stop hook
├── install.sh                  install, update, uninstall
├── tests/                      server and installer tests
├── SETUP.md                    instructions for an agent doing the setup
└── LICENSE                     MIT
```

## License

MIT © Rajesh Tippana
