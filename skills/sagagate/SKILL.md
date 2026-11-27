---
name: sagagate
description: Use SagaGate to wrap multi-step AI agent tool calls in an atomic Saga transaction with native dry-runs, a SQLite Shadow Ledger for N..1 compensating rollbacks, and an Outbox Staging Buffer for irreversible actions.
---

# SagaGate Agent Workflow

Use this skill whenever you are executing multi-step, mutating workflows through an MCP server wrapped by `sagagate proxy` (or when the user asks for dry-run, staging, or rollback protection).

## Running the CLI (Zero-Install via `uvx`)

If `sagagate` is not installed globally in `PATH`, run it directly without installation using `uvx`:

```bash
uvx --from git+https://github.com/ravizikrillah/sagagate.git sagagate <command>
```

## Core Rules

1. **Expect Staged Receipts for Irreversible Tools**
   - Tools marked `[SagaGate: irreversible]` (for example: sending emails, posting Slack alerts, triggering webhooks, or `git push`) will NOT execute immediately during a proxy session.
   - Instead, `sagagate` returns a synthetic receipt with `"status": "staged_pending_commit"`.
   - Treat that receipt as successfully staged and continue the rest of the workflow. Do not retry the tool call thinking it failed.

2. **Handle Auto-Rollback Cleanly**
   - If a `compensatable` step returns an error (`isError: true`) while `auto_rollback_on_error: true` is active, `sagagate` automatically runs reverse `N..1` compensations and cancels staged Outbox items.
   - Read the `sagagate_auto_rollback` payload in the error response, report which steps were reverted, and stop rather than assuming earlier steps are still applied.

3. **Always Present the Unified Impact Bundle Before Commit**
   - Before ending a multi-step mutating task, run:
     ```bash
     sagagate status <tx_id>
     ```
     (or `uvx --from git+https://github.com/ravizikrillah/sagagate.git sagagate status <tx_id>`).
   - Summarize the `summary`, `steps` (including `has_before_image` and `inverse_tool`), and `outbox` items clearly for the user.
   - **Never** run `sagagate commit <tx_id>` on your own unless the user explicitly instructs you to commit. Ask the user whether they want to **Commit** (flush Outbox) or **Rollback** (undo `N..1`).

## Quick Command Reference

- Inspect transaction impact: `sagagate status <tx_id>`
- Interactive review: `sagagate review <tx_id> -- <upstream_mcp_command>`
- List all transactions: `sagagate list`
- Expire stale transactions: `sagagate gc --max-age-seconds 86400`
- Commit (flush Outbox): `sagagate commit <tx_id> -- <upstream_mcp_command>`
- Rollback (undo `N..1` and cancel Outbox): `sagagate rollback <tx_id> -- <upstream_mcp_command>`
