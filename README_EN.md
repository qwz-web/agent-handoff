# Handoff (AI 应用总控台)

<p align="center">
  <a href="README.md">简体中文</a> | <strong>English</strong>
</p>

<p align="center">
  <img alt="Python 3.9+" src="https://img.shields.io/badge/Python-3.9%2B-3776AB?logo=python&logoColor=white" />
  <img alt="Zero Dependencies" src="https://img.shields.io/badge/Dependencies-Zero-2EA44F" />
  <img alt="Local First" src="https://img.shields.io/badge/Local--First-127.0.0.1-6F42C1" />
  <img alt="License MIT" src="https://img.shields.io/badge/License-MIT-blue.svg" />
</p>

A local-first web console, CLI, HTTP backend, and MCP server for **on-demand bidirectional session handoff between Codex and Claude Code**. Select a conversation, click once to sync, and continue seamlessly in the target assistant's native session with full history and tool context preserved.

```mermaid
flowchart LR
    A[Start in Codex] -->|Click "Sync to Claude"| B[Convert & Write Native Session]
    B --> C[Continue in Claude Code / Desktop]
    C -->|Click "Sync to Codex"| D[Append New Turns Back to Codex]
    D --> A
```

## Interface Preview

![Handoff dual-pane console and tool cards preview](docs/assets/console-preview.jpg)

> Side-by-side Codex and Claude native session comparison, one-click bidirectional sync and shared task management on the top bar, with tool calls and outputs rendered inline as read-only cards.

---

## Key Features

- **One-Click Bidirectional Handoff**: Browsing or refreshing never writes to native sessions. Clicking **Sync to Claude** or **Sync to Codex** reads the latest history, pairs the sessions on first sync, and reuses or incrementally appends on subsequent clicks.
- **Side-by-Side Dual-Pane Console**: Codex on the left, Claude on the right—organized per project with independent search, selection, and pagination. User messages align right, assistant messages align left, and tool calls/outputs render inline as read-only collapsible cards.
- **Native Format & Tool History Fidelity**:
  - **Codex → Claude**: Converts Codex rollouts (or paginated threads) into native Claude Code JSONL sessions. Completed shell commands (`Bash`), file edits, MCP calls (`mcp__server__tool`), image views (`Read`), and web searches (`WebSearch`) become native `tool_use` / `tool_result` pairs, while Codex-injected `AGENTS.md` and environment preambles are stripped automatically.
  - **Claude → Codex**: Uses the local `codex app-server` official importer for initial imports and supports safe in-place append on existing paired threads without misclassifying tool results as user prompts.
- **Desktop Deep-Link Integration**: On macOS, opens the target session directly via `claude://resume?session=<ID>` and `codex://threads/<ID>` without restarting the desktop app, while also providing CLI resume commands and a `--cli-only` mode.
- **Session Isolation & Safety Guards**: Independent threads under the same project are never merged. Divergent edits on both sides report a conflict instead of overwriting history. Deleting either native session locally automatically unlinks the pairing while keeping the remaining side intact.
- **Project Move / Rename Recovery**: Tracks stable project IDs and historical directories in a local SQLite database so you can keep browsing history and relink sessions after moving or renaming a project folder.
- **Zero Dependencies & Local-First**: Pure Python 3.9+ standard library (no `pip install` needed). Listens on `127.0.0.1` by default; all state and archives remain strictly on your machine.

---

## Requirements

- **OS**: **macOS** recommended (desktop deep links, Claude Desktop session cards, Finder reveal, and native folder picker are tailored for macOS; core CLI conversion works wherever local Codex/Claude data directories exist).
- **Python**: `Python 3.9+` (zero third-party runtime dependencies).
- **Local Assistants**: **Codex** (CLI or ChatGPT/Codex Desktop app—automatically locates `codex` from `PATH` or bundled under `/Applications` and `~/Applications`) and/or **Claude Code** (CLI / Claude Desktop).

---

## Quick Start (Web Console)

### 1. Clone and Launch

```bash
git clone https://github.com/qwz-web/agent-handoff.git
cd agent-handoff

# Start the local web console and HTTP backend (default port 8765)
python3 bridge_server.py serve --port 8765
```

Open in your browser:

👉 **http://127.0.0.1:8765/**

> Prefer CLI-only sessions without launching desktop apps? Pass `--cli-only`:
>
> ```bash
> python3 bridge_server.py serve --port 8765 --cli-only
> ```

### 2. Typical Handoff Workflow

1. **Choose a Project**: Pick a project from the left sidebar (or click **"打开其他文件夹"** / Open Another Folder to select any directory).
2. **Codex → Claude**: Select a Codex conversation in the left pane and click **"同步到 Claude"** (Sync to Claude) in the top action bar. By default, Claude Desktop opens the imported session directly; the UI also displays the `claude --resume <ID>` CLI command.
3. **Claude → Codex**: After continuing in Claude, return to the console, select the paired conversation in the right pane, and click **"同步到 Codex"** (Sync to Codex). New turns are appended back to the Codex thread, with both a desktop jump link and a terminal resume command.

### 3. Useful Console Controls

- **Pairing View & Filters**: Paired conversations are labeled **"共享会话"** (Shared Session). Click **"查看配对"** to highlight both sides simultaneously, or toggle **"仅看共享"** to filter to paired sessions only.
- **Unlink Pairing**: Open **"共享任务"** (Shared Tasks) from the top bar, select a task, and click **"解除共享"** (Unlink). Native sessions and already-synced messages on both sides remain untouched.
- **Project Relocation Recovery**: If a project directory is moved or renamed, you can inspect read-only history from missing projects and relink them to the new path without losing past sessions.

---

## On-Demand Sync Rules

| Scenario | Behavior |
| --- | --- |
| First sync | Creates a shared task, converts history, and binds both native session IDs |
| Repeated click with no new messages | Reuses the existing target session without duplicating messages or creating copies |
| New messages on source side | Verifies synced prefix and **appends in place** to the bound target session |
| New messages only on target side | Preserves target messages and switches back to the target session |
| Unsynced edits / rewrites on both sides | Reports `diverged_histories` conflict and **preserves both sides without overwriting** |
| Target session is busy or generating | Waits for completion/lock release or reports the wait reason in the UI |
| Native session deleted locally on one side | Automatically detects deletion and unlinks the shared task while preserving the other side |

> **Note**: When Codex turns are appended in place to a Claude session that is already open, reopen that session in Claude to refresh its in-memory view before sending new prompts.

---

## Advanced Usage

### 1. CLI Commands

All conversion commands run in **preview (dry-run) mode by default**. Append `--apply` once you have verified the target project and source session.

```bash
# Show CLI help
python3 -m session_bridge --help

# List recent sessions across projects (includes session_id, path, and real cwd)
python3 -m session_bridge sessions --recent

# Filter sessions for a specific project directory
python3 -m session_bridge sessions --project '/path/to/your-project'

# Inspect a single session (add --full to print normalized message content)
python3 -m session_bridge inspect \
  --from claude \
  --source '/Users/you/.claude/projects/<encoded-project>/<session-uuid>.jsonl' \
  --project '/path/to/your-project'

# Claude → Codex (omit --apply to preview first)
python3 -m session_bridge to-codex \
  --source '/Users/you/.claude/projects/<encoded-project>/<session-uuid>.jsonl' \
  --project '/path/to/your-project' \
  --apply

# Codex → Claude (--thread is recommended to handle paginated history)
python3 -m session_bridge to-claude \
  --thread '<codex-thread-id>' \
  --project '/path/to/your-project' \
  --apply
```

Common options:
- `--codex-bin <path>`: Explicitly specify the local `codex` binary path.
- `--codex-home <dir>` / `--claude-home <dir>`: Override default `~/.codex` / `~/.claude` directories.
- `--state-dir <dir>`: Override the local state and archive directory (defaults to `.session-bridge/`).
- `--desktop` / `--cli-only` / `--desktop-support <dir>`: Control desktop integration or select `Claude` / `Claude-3p` application support directories.
- `--allow-origin <origin>`: Allow additional local frontend origins in `serve` mode (repeatable).

<details>
<summary>Remove legacy hook entries (if upgrading from an older version)</summary>

```bash
# Preview hook entries created by older versions
python3 bridge_server.py remove-hooks

# Back up config files and remove only entries added by this app
python3 bridge_server.py remove-hooks --apply
```

</details>

### 2. MCP Server (stdio)

The bridge includes an MCP `2025-06-18` compliant stdio server that shares the same SQLite backend without requiring the HTTP server to run first:

```bash
python3 /path/to/agent-handoff/bridge_server.py mcp
```

Ready-to-customize configuration templates are provided under `config/`:
- Codex TOML template: [config/codex-mcp.example.toml](config/codex-mcp.example.toml)
- Generic MCP JSON template: [config/mcp-server.example.json](config/mcp-server.example.json)

Exposed MCP tools: `bridge_sessions`, `bridge_bind`, `bridge_get`, `bridge_history`, `bridge_switch`, `bridge_job`.

### 3. HTTP API & Python SDK

When running `bridge_server.py serve`, the server writes its local URL and persistent API token to `.session-bridge/backend/connection.json` (user-readable only). You can drive it programmatically with the built-in Python client:

```python
from session_bridge.client import BridgeClient

bridge = BridgeClient(".session-bridge/backend/connection.json")
choices = bridge.sessions(scope="recent")

task = bridge.bind(
    project="/path/to/your-project",
    source_vendor="codex",
    session_id="<codex-thread-id>",
)
job = bridge.switch(task["id"], "claude", task["revision"])
result = bridge.wait_job(job["id"])
print(result["activation"]["resume_command"])
```

For full HTTP endpoint references and state-machine details, see [docs/backend-api.md](docs/backend-api.md) (in Chinese).

---

## Offline Demo Scenarios

Want to test multi-turn cross-assistant handoffs (including tool output propagation, regression testing, and cross-review) without touching your own repositories? Run the bundled offline generator:

```bash
python3 examples/interview/prepare.py
```

This creates two isolated synthetic Git repositories (`voice-replay` and `order-audit`) under the git-ignored `work/` folder. Walkthrough prompts are available in [docs/interview-demo.md](docs/interview-demo.md) and [docs/interview-tools.md](docs/interview-tools.md) (in Chinese).

---

## Data Safety & Conversion Boundaries

| Data Type | Handling |
| --- | --- |
| User prompts, assistant replies, roles, ordering, timestamps | Preserved and converted to target native format |
| Project `cwd` & branch metadata | Preserved and validated against the selected project |
| Codex tool calls, outputs, file edits, image views, web search | Paired calls become native Claude `tool_use` / `tool_result` cards; unpaired calls fall back to readable text |
| Claude tool history → Codex | Stored as labeled assistant-side history records matching the official importer format; originals archived locally |
| Public reasoning summaries | Preserved in Codex → Claude conversion |
| Private reasoning, signatures, internal model state | Excluded from target model context; originals remain in local archive |
| Images, audio, attachments, subagent side-files | Binary payloads are not copied; readable paths/references are preserved |
| Historical shell commands & patches | **Stored as read-only history only—never re-executed or re-applied** |
| Multiple threads in the same project | Tracked and paired independently—never auto-merged |

**Privacy Notes**:
- Conversion receipts, raw snapshots, the SQLite database, and local API tokens live under `.session-bridge/`, which is ignored by Git. Never commit `.session-bridge/` to a public repository.
- Claude Desktop card metadata discovery is a read-only compatibility layer; if your desktop build differs, use `--cli-only` to work strictly with CLI sessions.

---

## Project Structure

```text
.
├── bridge_server.py            # Main launcher (Web / HTTP / MCP / CLI)
├── pyproject.toml              # Package metadata (stdlib only, zero dependencies)
├── session_bridge/             # Core backend, discovery, converters, and Web UI
│   ├── web/index.html          # Dual-pane local web console
│   ├── backend.py              # Task bindings, state machine, SQLite store
│   ├── http_server.py          # Local HTTP API and page token auth
│   ├── mcp_server.py           # MCP stdio server
│   ├── cli.py / client.py      # CLI entry point and Python client SDK
│   ├── discovery.py            # Codex / Claude session and desktop card discovery
│   ├── codex_to_claude.py      # Codex rollout → Claude native JSONL converter
│   ├── claude_to_codex.py      # Claude → Codex history & tool formatter
│   ├── codex_append.py         # Native Codex thread in-place appender
│   ├── rpc.py / native.py      # Codex app-server official import & read client
│   ├── sync.py / sync_native.py# Bidirectional incremental sync & conflict guards
│   ├── projects.py / desktop.py# Project relocation recovery & desktop deep links
│   └── history.py              # Normalized message model & parent-chain resolver
├── config/                     # MCP client configuration templates
├── docs/                       # Architecture, API, official import & demo docs (ZH)
├── examples/                   # Synthetic offline demo repositories
└── tests/                      # Unit tests and isolated runtime integration tests
```

---

## Development & Testing

```bash
# Run unit tests (isolated; does not touch real chats or call models)
python3 -m unittest discover -s tests -v

# Run local Codex runtime integration tests (uses temporary directories, no model calls)
SESSION_BRIDGE_INTEGRATION=1 python3 -m unittest discover -s tests -v
```

---

## Additional Documentation

> Note: Detailed technical docs under `docs/` are currently written in Chinese.

- [HTTP API, Backend & MCP Integration Guide](docs/backend-api.md)
- [Official Codex Import Protocol Mapping](docs/official-import.md)
- [Quick Demo Handoff Prompts](docs/interview-demo.md)
- [Tool-Heavy Multi-Turn Demo Scripts](docs/interview-tools.md)

---

## Acknowledgments & License

- The Codex → Claude converter is adapted from [claudeimportfromcodex](https://github.com/FredrikAhman/claudeimportfromcodex) (MIT License, Copyright (c) 2026 FredrikAhman).
- The Claude → Codex import path builds on the local OpenAI Codex `codex app-server` official import protocol.
- Released under the [MIT License](LICENSE).
