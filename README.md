# Codex Orchestrator

An [Antigravity](https://antigravity.google) plugin that turns your main agent into a **PM + Architect + Code Reviewer** while delegating atomic coding tasks to your local **Codex CLI** — complete with a live **Workers** MCP App dashboard.

将 Antigravity 主 Agent 定位为 **PM（需求对齐）+ 架构师（方案与拆解）+ Code Reviewer（独立验收）**，将具体编码实现派发给本地 **Codex CLI** 执行，并提供实时可视化的 **Workers** 监控面板。

---

## Features / 核心能力

- **Structured Workflow Rules (`rules/AGENTS.md`)**: Enforces align-first, atomic task decomposition, explicit dispatch specs, and independent `git diff` + test verification.
- **Cross-Platform Codex Dispatcher (`skills/codex-dispatch`)**:
  - `scripts/dispatch.py` — zero-dependency Python 3 wrapper for **Windows, macOS, and Linux** (UTF-8 stdin piping, real-time JSONL stream parsing, session resume for targeted rework).
  - `scripts/dispatch.ps1` — Windows PowerShell compatibility wrapper.
  - Zero-config default: uses your default Codex CLI configuration out of the box, with optional `--profile` support.
- **Live Workers Monitor (`mcp/workers_server.py`)**:
  - Zero-dependency Python 3 MCP App server with a self-contained HTML UI (`workers_app.html`).
  - Openable from Antigravity's side pane (`+` menu -> **workers**) or left sidebar.
  - Tracks running, failed, and interrupted Codex CLI tasks in real time, supports stopping running tasks and dismissing finished/failed items.

---

## Prerequisites / 前置条件

1. **Antigravity** (App, IDE, or CLI)
2. **Python 3.9+** available in `PATH` (`python` on Windows; `python` or `python3` on macOS/Linux)
3. **[Codex CLI](https://github.com/openai/codex)** installed (`codex` in `PATH`) and signed in

---

## Installation / 安装方式

### Option 1: Install via Antigravity CLI or Chat (Recommended)

```bash
agy plugin install https://github.com/Frogcar/codex-orchestrator
```

Or run directly in an Antigravity chat session:

```text
/plugin install https://github.com/Frogcar/codex-orchestrator
```

### Option 2: Manual Global Install

Clone this repository into your global Antigravity plugins directory:

- **macOS / Linux**:
  ```bash
  git clone https://github.com/Frogcar/codex-orchestrator.git ~/.gemini/config/plugins/codex-orchestrator
  ```
- **Windows (PowerShell)**:
  ```powershell
  git clone https://github.com/Frogcar/codex-orchestrator.git "$env:USERPROFILE\.gemini\config\plugins\codex-orchestrator"
  ```

### Option 3: Team Sharing via Workspace `.agents/plugins/`

Place this plugin inside your project repository at `.agents/plugins/codex-orchestrator/` and commit it to Git so teammates get it automatically when opening the project.

---

## Optional: Dedicated `worker` Profile for Codex CLI

By default, `dispatch.py` / `dispatch.ps1` runs `codex exec` using your default Codex CLI settings (no extra setup required).

If you want a dedicated non-interactive profile for delegated coding tasks (for example, setting `approval_policy = "never"` or pinning a specific model), copy the snippet from [`examples/worker.config.toml`](./examples/worker.config.toml) into your `~/.codex/config.toml` (`%USERPROFILE%\.codex\config.toml` on Windows), then pass `--profile worker` (or `-Profile worker`).

---

## macOS / Linux Note (`python` vs `python3`)

`mcp_config.json` uses `"command": "python"` by default so it works cleanly on Windows (where `python3` is often a Microsoft Store alias) as well as POSIX environments with `python` in `PATH`.

If your macOS/Linux environment only provides `python3` (and not `python`), either:
- symlink/shim `python` -> `python3` (e.g. `brew` / `python-is-python3`), **or**
- change `"command": "python"` to `"python3"` in `mcp_config.json`.

---

## Repository Layout

```text
codex-orchestrator/
├── plugin.json                              # Antigravity plugin manifest
├── mcp_config.json                          # Workers MCP App server config
├── assets/
│   └── logo.svg                             # Plugin icon
├── rules/
│   └── AGENTS.md                            # PM + Architect + Reviewer workflow rules
├── skills/
│   └── codex-dispatch/
│       ├── SKILL.md                         # Dispatch & rework SOP
│       └── scripts/
│           ├── dispatch.py                  # Cross-platform Python 3 dispatcher
│           └── dispatch.ps1                 # Windows PowerShell dispatcher
├── mcp/
│   ├── workers_server.py                    # Zero-dependency MCP App server
│   ├── workers_app.html                     # Live workers monitor UI
│   └── vendor/
│       └── ext-apps-sdk.js                  # Bundled @modelcontextprotocol/ext-apps SDK
└── examples/
    └── worker.config.toml                   # Optional Codex worker profile template
```

---

## License

Licensed under the [Apache License 2.0](./LICENSE).
