# SagaGate

[![CI](https://github.com/ravizikrillah/sagagate/actions/workflows/ci.yml/badge.svg)](https://github.com/ravizikrillah/sagagate/actions/workflows/ci.yml)

**Transactional dry-run, Shadow Ledger, and compensating rollback proxy for MCP (`stdio` and Streamable HTTP) tool calls.**

AI coding and operations agents routinely run multi-step workflows across local files, databases, infrastructure tools, and external APIs. If step 4 of 6 fails, steps 1 through 3 have already mutated state. Meanwhile, irreversible actions (sending emails, firing webhooks, pushing to git) cannot be undone once executed.

`SagaGate` sits between your MCP client (Claude Code, Cursor, Antigravity, or custom agents) and any upstream MCP `stdio` server. It wraps a session in a `SagaTransactionID` and enforces per-tool contracts defined in YAML.

## How It Works

```text
[AI Agent / MCP Client]
         │
         │  JSON-RPC 2.0 (stdio)
         ▼
  [SagaGate Proxy] ──► Reads tool contract (sagagate.yaml)
         │
         ├── passthrough     ──► Forward directly to upstream MCP server
         ├── native_dry_run  ──► Inject dry-run flags (e.g. dry_run: true)
         ├── compensatable   ──► Capture before-image (fs snapshot or reader tool),
         │                       execute, and store inverse payload in Shadow Ledger
         └── irreversible    ──► Stage in Outbox (SQLite) and return synthetic receipt
         │
         ▼
[Unified Impact Bundle]
   ├── sagagate commit <tx_id>    (flush staged Outbox actions in order)
   └── sagagate rollback <tx_id>  (cancel Outbox and run N..1 compensations)
```

### Tool Contract Modes

Every tool in `sagagate.yaml` maps to one of four modes:

1. **`passthrough`**: Read-only tools forwarded without recording.
2. **`native_dry_run`**: Merges `dry_run_args` (such as `dry_run: true`) into the tool arguments while the transaction is open.
3. **`compensatable`**: Captures a before-image before calling the upstream tool:
   - Set `fs_path_arg` (for example, `path`) to automatically snapshot local files before writes and restore or delete them on rollback.
   - Set `compensate_tool` and `inverse_args` (supporting `${args.*}`, `${result.*}`, and `${before.*}` templates) to undo remote or database mutations in reverse `N..1` order.
   - When `auto_rollback_on_error: true`, any `isError: true` or JSON-RPC failure automatically triggers a reverse `N..1` rollback of all prior compensatable steps.
4. **`irreversible`**: Never forwarded during the proxy session. The call is stored in the SQLite Outbox and the agent receives a synthetic receipt (`"status": "staged_pending_commit"`). Staged actions only run when you explicitly execute `sagagate commit`.

## Installation

Requires Python 3.11+ and `uv`.

### Zero-Install with `uvx` (Recommended)

Run `sagagate` directly from GitHub without cloning or installing globally:

```bash
uvx --from git+https://github.com/ravizikrillah/sagagate.git sagagate --help
```

### Local Clone (Development & Tests)

```bash
git clone https://github.com/ravizikrillah/sagagate.git
cd sagagate
uv sync --extra dev
uv run pytest -v
```

## Quickstart

### 1. Wrap an MCP Server in Your Client Config

Copy [`examples/mcp_config.json`](examples/mcp_config.json) into your MCP client configuration (runs with zero local installation via `uvx`):

```json
{
  "mcpServers": {
    "demo-enterprise-sagagate": {
      "command": "uvx",
      "args": [
        "--from",
        "git+https://github.com/ravizikrillah/sagagate.git",
        "sagagate",
        "proxy",
        "--tx",
        "tx-session-01",
        "--contracts",
        "examples/sagagate.yaml",
        "--",
        "python3",
        "examples/demo_server.py",
        "--state",
        "/tmp/sagagate_demo_state.json"
      ]
    }
  }
}
```

### 2. Inspect, Review, Commit, or Rollback via CLI

Human-friendly interactive review (prints summary, Outbox items, and active resource locks, then prompts to commit or rollback):

```bash
uv run sagagate review tx-session-01 -- python3 examples/demo_server.py --state /tmp/sagagate_demo_state.json
```

Check the raw Unified Impact Bundle as JSON:

```bash
uv run sagagate status tx-session-01
```

Commit the transaction (flushes all staged `irreversible` Outbox items in sequence):

```bash
uv run sagagate commit tx-session-01 -- python3 examples/demo_server.py --state /tmp/sagagate_demo_state.json
```

Or roll back the transaction (cancels the Outbox and executes `N..1` compensations):

```bash
uv run sagagate rollback tx-session-01 -- python3 examples/demo_server.py --state /tmp/sagagate_demo_state.json
```

List all recorded transactions or expire stale open transactions:

```bash
uv run sagagate list
uv run sagagate gc --max-age-seconds 86400
```

### 3. Streamable HTTP MCP Proxy & Resource Locks

Wrap a remote or local Streamable HTTP MCP endpoint:

```bash
uv run sagagate proxy-http \
  --tx tx-http-01 \
  --ttl 3600 \
  --contracts examples/sagagate.yaml \
  --listen 127.0.0.1:8787 \
  --upstream-url http://127.0.0.1:9000/mcp
```

Add `lock_key` in `sagagate.yaml` (or use `fs_path_arg`, which locks `fs:<path>` automatically) to prevent concurrent open transactions from mutating the same file or database record.

### 4. Ready-to-Use Contract Presets

Sample contracts for popular MCP servers are in `examples/contracts/`:
- `examples/contracts/github.yaml`
- `examples/contracts/postgres.yaml`
- `examples/contracts/slack.yaml`

## Installing the Agent Skill

This repository includes an agent skill at [`skills/sagagate/SKILL.md`](skills/sagagate/SKILL.md) that teaches AI agents how to interpret `staged_pending_commit` receipts, respect `auto_rollback_on_error`, and present the Unified Impact Bundle before asking for commit approval.

Install via `skills.sh` CLI (once published to GitHub):

```bash
npx skills add ravizikrillah/sagagate
```

Or install the skill from a local clone:

```bash
chmod +x install-skill.sh
./install-skill.sh
```

The installer copies `SKILL.md` into `~/.agents/skills/sagagate/` and, if present, `~/.gemini/antigravity-cli/skills/sagagate/` and `~/.claude/skills/sagagate/`.

## Project Layout

- `sagagate/ledger.py`: SQLite WAL Shadow Ledger, Outbox Staging, TTL/GC, and Resource Locks.
- `sagagate/contracts.py`: YAML contract loader (`x-saga-contract`) and template renderer.
- `sagagate/router.py`: Shared MCP tool routing, lock enforcement, and contract execution.
- `sagagate/executor.py`: Upstream MCP `stdio` and Streamable HTTP clients, filesystem snapshot/restore, and Commit/Rollback executor.
- `sagagate/proxy.py`: Intercepting MCP `stdio` proxy.
- `sagagate/http_proxy.py`: Intercepting MCP Streamable HTTP proxy.
- `sagagate/cli.py`: CLI entrypoint (`proxy`, `proxy-http`, `status`, `review`, `list`, `gc`, `commit`, `rollback`).
- `examples/`: Stateful demo MCP server, sample `sagagate.yaml`, `mcp_config.json`, and `contracts/` presets.
- `skills/sagagate/SKILL.md`: Agent skill definition.
- `tests/test_sagagate.py`: End-to-end tests covering staging, commit, manual/auto rollback, `before_image_tool`, resource locks, TTL/GC, `review`, and Streamable HTTP proxy.

## License

MIT
