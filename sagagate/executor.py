"""Upstream MCP stdio client and SagaGate Commit/Rollback executor."""

from __future__ import annotations

import base64
import json
import subprocess
import sys
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sagagate.ledger import ShadowLedger


class UpstreamMCPError(RuntimeError):
    """Raised when the upstream MCP server fails or returns a protocol error."""


class UpstreamMCPClient:
    """Minimal synchronous MCP stdio JSON-RPC 2.0 client."""

    def __init__(self, command: list[str]) -> None:
        self.command = command
        self._next_id = 1
        self._proc = subprocess.Popen(
            command,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=sys.stderr,
            text=True,
            encoding="utf-8",
            bufsize=1,
        )

    def request(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        if self._proc.stdin is None or self._proc.stdout is None:
            raise UpstreamMCPError("Upstream MCP process pipes are closed")

        req_id = self._next_id
        self._next_id += 1
        payload: dict[str, Any] = {"jsonrpc": "2.0", "id": req_id, "method": method}
        if params is not None:
            payload["params"] = params

        self._proc.stdin.write(json.dumps(payload) + "\n")
        self._proc.stdin.flush()

        while True:
            line = self._proc.stdout.readline()
            if line == "":
                raise UpstreamMCPError(
                    f"Upstream MCP server exited unexpectedly while waiting for '{method}'"
                )
            line = line.strip()
            if not line:
                continue
            msg = json.loads(line)
            if "id" not in msg:
                # Ignore server notifications for synchronous calls
                continue
            if msg["id"] != req_id:
                continue
            if "error" in msg and msg["error"] is not None:
                raise UpstreamMCPError(json.dumps(msg["error"]))
            return msg.get("result", {})

    def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        if self._proc.stdin is None:
            return
        payload: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            payload["params"] = params
        self._proc.stdin.write(json.dumps(payload) + "\n")
        self._proc.stdin.flush()

    def initialize(self) -> dict[str, Any]:
        res = self.request(
            "initialize",
            {
                "protocolVersion": "2026-07-28",
                "capabilities": {},
                "clientInfo": {"name": "sagagate", "version": "0.1.0"},
            },
        )
        self.notify("notifications/initialized")
        return res

    def call_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        return self.request("tools/call", {"name": name, "arguments": arguments})

    def close(self) -> None:
        if self._proc.stdin:
            try:
                self._proc.stdin.close()
            except OSError:
                pass
        try:
            self._proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            self._proc.terminate()
            self._proc.wait(timeout=3)

    def __enter__(self) -> "UpstreamMCPClient":
        return self

    def __exit__(self, *_: Any) -> None:
        self.close()


class UpstreamHTTPClient:
    """Minimal synchronous MCP Streamable HTTP JSON-RPC 2.0 client."""

    def __init__(self, endpoint_url: str, timeout: float = 15.0) -> None:
        self.endpoint_url = endpoint_url
        self.timeout = timeout
        self._next_id = 1
        self.session_id: str | None = None

    def _post(self, payload: dict[str, Any]) -> dict[str, Any] | None:
        data = json.dumps(payload).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        if self.session_id:
            headers["Mcp-Session-Id"] = self.session_id
        req = urllib.request.Request(
            self.endpoint_url, data=data, headers=headers, method="POST"
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                sid = resp.headers.get("Mcp-Session-Id")
                if sid:
                    self.session_id = sid
                raw = resp.read().decode("utf-8").strip()
                if not raw:
                    return None
                return json.loads(raw)
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")
            raise UpstreamMCPError(f"HTTP {exc.code}: {body}") from exc
        except urllib.error.URLError as exc:
            raise UpstreamMCPError(f"HTTP connection error: {exc.reason}") from exc

    def request(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        req_id = self._next_id
        self._next_id += 1
        payload: dict[str, Any] = {"jsonrpc": "2.0", "id": req_id, "method": method}
        if params is not None:
            payload["params"] = params
        msg = self._post(payload)
        if msg is None:
            return {}
        if "error" in msg and msg["error"] is not None:
            raise UpstreamMCPError(json.dumps(msg["error"]))
        return msg.get("result", {})

    def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        payload: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            payload["params"] = params
        self._post(payload)

    def initialize(self) -> dict[str, Any]:
        res = self.request(
            "initialize",
            {
                "protocolVersion": "2026-07-28",
                "capabilities": {},
                "clientInfo": {"name": "sagagate", "version": "0.2.0"},
            },
        )
        self.notify("notifications/initialized")
        return res

    def call_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        return self.request("tools/call", {"name": name, "arguments": arguments})

    def close(self) -> None:
        return None

    def __enter__(self) -> "UpstreamHTTPClient":
        return self

    def __exit__(self, *_: Any) -> None:
        self.close()


def capture_fs_snapshot(file_path: str | Path) -> dict[str, Any]:
    path = Path(file_path)
    if not path.exists():
        return {"_fs_snapshot": True, "path": str(path), "existed": False}
    raw = path.read_bytes()
    return {
        "_fs_snapshot": True,
        "path": str(path),
        "existed": True,
        "content_b64": base64.b64encode(raw).decode("ascii"),
    }


def restore_fs_snapshot(snapshot: dict[str, Any]) -> dict[str, Any]:
    path = Path(snapshot["path"])
    if not snapshot.get("existed", False):
        if path.exists():
            path.unlink()
        return {"restored": str(path), "action": "deleted"}
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = base64.b64decode(snapshot["content_b64"].encode("ascii"))
    path.write_bytes(raw)
    return {"restored": str(path), "action": "restored_content", "bytes": len(raw)}


def extract_json_from_mcp_result(result: dict[str, Any]) -> dict[str, Any]:
    """Extracts structured JSON from an MCP tool result's content text if possible."""
    if isinstance(result.get("structuredContent"), dict):
        return result["structuredContent"]
    for block in result.get("content", []):
        if block.get("type") == "text":
            text = block.get("text", "").strip()
            if text.startswith("{") and text.endswith("}"):
                try:
                    parsed = json.loads(text)
                    if isinstance(parsed, dict):
                        return parsed
                except json.JSONDecodeError:
                    pass
    return {}


class SagaExecutor:
    """Executes Commit (Outbox flush) and Rollback (N..1 compensation) for a transaction."""

    def __init__(self, ledger: ShadowLedger) -> None:
        self.ledger = ledger

    def _open_client(
        self,
        upstream_cmd: list[str] | None = None,
        upstream_url: str | None = None,
    ) -> UpstreamMCPClient | UpstreamHTTPClient:
        if upstream_url:
            return UpstreamHTTPClient(upstream_url)
        if upstream_cmd:
            return UpstreamMCPClient(upstream_cmd)
        raise ValueError("Either upstream_cmd or upstream_url is required")

    def commit(
        self,
        tx_id: str,
        upstream_cmd: list[str] | None = None,
        upstream_url: str | None = None,
    ) -> dict[str, Any]:
        tx = self.ledger.get_transaction(tx_id)
        if tx is None:
            raise ValueError(f"Transaction '{tx_id}' not found")
        if tx.get("expires_at") and tx["status"] == "open":
            now = datetime.now(timezone.utc).isoformat()
            if tx["expires_at"] <= now:
                self.ledger.gc_expired()
                raise ValueError(f"Transaction '{tx_id}' has expired and was cancelled")
        if tx["status"] != "open":
            raise ValueError(
                f"Cannot commit transaction '{tx_id}' with status '{tx['status']}'"
            )

        outbox = [o for o in self.ledger.get_outbox_items(tx_id) if o.status == "staged"]
        flushed: list[dict[str, Any]] = []

        if outbox:
            with self._open_client(upstream_cmd, upstream_url) as client:
                client.initialize()
                for item in outbox:
                    res = client.call_tool(item.tool_name, item.args)
                    self.ledger.mark_outbox_flushed(item.id, res)
                    flushed.append(
                        {"outbox_id": item.id, "tool": item.tool_name, "result": res}
                    )

        self.ledger.set_transaction_status(tx_id, "committed")
        return {
            "tx_id": tx_id,
            "status": "committed",
            "flushed_outbox_count": len(flushed),
            "flushed": flushed,
        }

    def rollback(
        self,
        tx_id: str,
        upstream_cmd: list[str] | None = None,
        upstream_url: str | None = None,
        client: Any = None,
        final_status: str = "rolled_back",
    ) -> dict[str, Any]:
        tx = self.ledger.get_transaction(tx_id)
        if tx is None:
            raise ValueError(f"Transaction '{tx_id}' not found")

        cancelled_count = self.ledger.cancel_staged_outbox(tx_id)
        steps = [
            s
            for s in self.ledger.get_steps(tx_id, reverse=True)
            if s.mode == "compensatable" and not s.compensated
        ]

        compensated_log: list[dict[str, Any]] = []
        owns_client = False
        needs_upstream = any(s.inverse_tool for s in steps)

        if needs_upstream and client is None:
            client = self._open_client(upstream_cmd, upstream_url)
            client.initialize()
            owns_client = True

        try:
            for step in steps:
                action_result: dict[str, Any] = {}
                if step.before_image and step.before_image.get("_fs_snapshot"):
                    action_result["fs_restore"] = restore_fs_snapshot(step.before_image)
                if step.inverse_tool and client is not None:
                    inv_args = step.inverse_args or {}
                    action_result["inverse_call"] = client.call_tool(
                        step.inverse_tool, inv_args
                    )
                self.ledger.mark_step_compensated(step.id)
                compensated_log.append(
                    {
                        "seq": step.seq,
                        "tool": step.tool_name,
                        "inverse_tool": step.inverse_tool,
                        "result": action_result,
                    }
                )
        finally:
            if owns_client and client is not None:
                client.close()

        self.ledger.set_transaction_status(tx_id, final_status)
        return {
            "tx_id": tx_id,
            "status": final_status,
            "cancelled_outbox_count": cancelled_count,
            "compensated_steps_count": len(compensated_log),
            "compensated": compensated_log,
        }
