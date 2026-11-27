"""Minimal stateful MCP stdio server for demonstrating and testing SagaGate."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any


def _load_state(state_path: Path) -> dict[str, Any]:
    if not state_path.exists():
        return {"records": {}, "alerts": [], "next_id": 1}
    return json.loads(state_path.read_text(encoding="utf-8"))


def _save_state(state_path: Path, state: dict[str, Any]) -> None:
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(json.dumps(state, indent=2), encoding="utf-8")


TOOLS = [
    {
        "name": "read_status",
        "description": "Read current mock enterprise state (read-only).",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "fs_write_file",
        "description": "Write text content to a local file path.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "content": {"type": "string"},
            },
            "required": ["path", "content"],
        },
    },
    {
        "name": "db_insert_record",
        "description": "Insert a record into the mock database.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "table": {"type": "string"},
                "name": {"type": "string"},
            },
            "required": ["table", "name"],
        },
    },
    {
        "name": "db_delete_record",
        "description": "Delete a record from the mock database by id.",
        "inputSchema": {
            "type": "object",
            "properties": {"id": {"type": "string"}},
            "required": ["id"],
        },
    },
    {
        "name": "db_get_record",
        "description": "Read a record from the mock database by id.",
        "inputSchema": {
            "type": "object",
            "properties": {"id": {"type": "string"}},
            "required": ["id"],
        },
    },
    {
        "name": "db_update_record",
        "description": "Update a record name in the mock database by id.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "id": {"type": "string"},
                "name": {"type": "string"},
            },
            "required": ["id", "name"],
        },
    },
    {
        "name": "infra_apply",
        "description": "Apply infrastructure changes (supports dry_run).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "resource": {"type": "string"},
                "dry_run": {"type": "boolean"},
            },
            "required": ["resource"],
        },
    },
    {
        "name": "send_slack_alert",
        "description": "Send an irreversible Slack alert to #ops.",
        "inputSchema": {
            "type": "object",
            "properties": {"message": {"type": "string"}},
            "required": ["message"],
        },
    },
    {
        "name": "failing_step",
        "description": "Simulates a downstream API failure.",
        "inputSchema": {"type": "object", "properties": {}},
    },
]


def _handle_call(state_path: Path, name: str, args: dict[str, Any]) -> dict[str, Any]:
    state = _load_state(state_path)

    if name == "read_status":
        return {"content": [{"type": "text", "text": json.dumps(state)}]}

    if name == "fs_write_file":
        target = Path(args["path"])
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(args["content"], encoding="utf-8")
        return {
            "content": [
                {"type": "text", "text": json.dumps({"written": str(target)})}
            ]
        }

    if name == "db_insert_record":
        rec_id = f"rec-{state['next_id']}"
        state["next_id"] += 1
        state["records"][rec_id] = {"table": args["table"], "name": args["name"]}
        _save_state(state_path, state)
        return {
            "content": [
                {"type": "text", "text": json.dumps({"id": rec_id, "created": True})}
            ]
        }

    if name == "db_delete_record":
        rec_id = str(args["id"])
        existed = rec_id in state["records"]
        state["records"].pop(rec_id, None)
        _save_state(state_path, state)
        return {
            "content": [
                {"type": "text", "text": json.dumps({"id": rec_id, "deleted": existed})}
            ]
        }

    if name == "db_get_record":
        rec_id = str(args["id"])
        rec = state["records"].get(rec_id, {})
        return {
            "content": [
                {"type": "text", "text": json.dumps({"id": rec_id, **rec})}
            ]
        }

    if name == "db_update_record":
        rec_id = str(args["id"])
        if rec_id not in state["records"]:
            return {
                "content": [{"type": "text", "text": f"Record {rec_id} not found"}],
                "isError": True,
            }
        state["records"][rec_id]["name"] = args["name"]
        _save_state(state_path, state)
        return {
            "content": [
                {"type": "text", "text": json.dumps({"id": rec_id, "name": args["name"]})}
            ]
        }

    if name == "infra_apply":
        dry_run = bool(args.get("dry_run", False))
        return {
            "content": [
                {
                    "type": "text",
                    "text": json.dumps(
                        {
                            "resource": args["resource"],
                            "dry_run": dry_run,
                            "applied": not dry_run,
                        }
                    ),
                }
            ]
        }

    if name == "send_slack_alert":
        state["alerts"].append(args["message"])
        _save_state(state_path, state)
        return {
            "content": [
                {
                    "type": "text",
                    "text": json.dumps({"sent": True, "message": args["message"]}),
                }
            ]
        }

    if name == "failing_step":
        return {
            "content": [
                {"type": "text", "text": "Simulated downstream 503 Service Unavailable"}
            ],
            "isError": True,
        }

    return {
        "content": [{"type": "text", "text": f"Unknown tool: {name}"}],
        "isError": True,
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--state", required=True, help="Path to JSON state file")
    parsed = parser.parse_args()
    state_path = Path(parsed.state)

    for raw in sys.stdin:
        line = raw.strip()
        if not line:
            continue
        msg = json.loads(line)
        req_id = msg.get("id")
        method = msg.get("method", "")
        params = msg.get("params") or {}

        if req_id is None:
            continue

        if method == "initialize":
            result = {
                "protocolVersion": "2026-07-28",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "demo-enterprise-mcp", "version": "0.1.0"},
            }
        elif method == "tools/list":
            result = {"tools": TOOLS}
        elif method == "tools/call":
            result = _handle_call(
                state_path, params.get("name", ""), params.get("arguments") or {}
            )
        else:
            result = {}

        sys.stdout.write(
            json.dumps({"jsonrpc": "2.0", "id": req_id, "result": result}) + "\n"
        )
        sys.stdout.flush()


if __name__ == "__main__":
    main()
