"""Shared MCP tool routing, resource locking, and contract enforcement."""

from __future__ import annotations

import json
from typing import Any, Protocol

from sagagate.contracts import ContractRegistry, render_template
from sagagate.executor import (
    SagaExecutor,
    UpstreamMCPError,
    capture_fs_snapshot,
    extract_json_from_mcp_result,
)
from sagagate.ledger import ShadowLedger


class MCPTransportClient(Protocol):
    def request(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]: ...
    def notify(self, method: str, params: dict[str, Any] | None = None) -> None: ...
    def call_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]: ...


class SagaToolRouter:
    """Routes MCP JSON-RPC requests through SagaGate contracts and Shadow Ledger."""

    def __init__(
        self,
        tx_id: str,
        registry: ContractRegistry,
        ledger: ShadowLedger,
        tx_description: str = "",
        ttl_seconds: int | None = None,
    ) -> None:
        self.tx_id = tx_id
        self.registry = registry
        self.ledger = ledger
        self.executor = SagaExecutor(ledger)
        self.ledger.ensure_transaction(
            tx_id, description=tx_description, ttl_seconds=ttl_seconds
        )

    def handle_request(
        self,
        client: MCPTransportClient,
        method: str,
        params: dict[str, Any] | None,
    ) -> dict[str, Any]:
        if method == "tools/list":
            return self._handle_tools_list(client, params)
        if method == "tools/call":
            return self._handle_tools_call(client, params or {})
        return client.request(method, params)

    def _handle_tools_list(
        self, client: MCPTransportClient, params: dict[str, Any] | None
    ) -> dict[str, Any]:
        res = client.request("tools/list", params)
        tools = res.get("tools", [])
        for tool in tools:
            name = tool.get("name", "")
            contract = self.registry.get(name)
            desc = tool.get("description", "")
            tag = f"[SagaGate: {contract.mode}]"
            if tag not in desc:
                tool["description"] = f"{tag} {desc}".strip()
        return res

    def _handle_tools_call(
        self, client: MCPTransportClient, params: dict[str, Any]
    ) -> dict[str, Any]:
        tx = self.ledger.get_transaction(self.tx_id)
        if tx and tx["status"] != "open":
            return {
                "content": [
                    {
                        "type": "text",
                        "text": f"SagaGate error: transaction '{self.tx_id}' is '{tx['status']}', not 'open'.",
                    }
                ],
                "isError": True,
            }

        tool_name = params.get("name", "")
        arguments = dict(params.get("arguments") or {})
        contract = self.registry.get(tool_name)

        if contract.mode == "passthrough":
            return client.call_tool(tool_name, arguments)

        if contract.mode == "native_dry_run":
            dry_args = {**arguments, **contract.dry_run_args}
            res = client.call_tool(tool_name, dry_args)
            self.ledger.record_step(
                tx_id=self.tx_id,
                tool_name=tool_name,
                mode="native_dry_run",
                args=dry_args,
                result=extract_json_from_mcp_result(res),
            )
            return res

        if contract.mode == "irreversible":
            receipt = {
                "status": "staged_pending_commit",
                "tx_id": self.tx_id,
                "tool": tool_name,
                "message": (
                    f"Action '{tool_name}' staged in SagaGate Outbox. "
                    f"Run 'sagagate commit {self.tx_id}' to execute."
                ),
            }
            outbox_id = self.ledger.stage_outbox(
                tx_id=self.tx_id,
                tool_name=tool_name,
                args=arguments,
                synthetic_receipt=receipt,
            )
            receipt["outbox_id"] = outbox_id
            return {
                "content": [{"type": "text", "text": json.dumps(receipt)}],
                "isError": False,
            }

        # mode == "compensatable"
        lock_target = contract.lock_key
        if not lock_target and contract.fs_path_arg and contract.fs_path_arg in arguments:
            lock_target = f"fs:{arguments[contract.fs_path_arg]}"
        if lock_target:
            resolved_key = str(render_template(lock_target, args=arguments))
            ok, holder = self.ledger.acquire_lock(self.tx_id, resolved_key)
            if not ok:
                return {
                    "content": [
                        {
                            "type": "text",
                            "text": json.dumps(
                                {
                                    "error": "resource_locked",
                                    "resource": resolved_key,
                                    "held_by_tx": holder,
                                }
                            ),
                        }
                    ],
                    "isError": True,
                }

        before_image: dict[str, Any] | None = None
        if contract.fs_path_arg and contract.fs_path_arg in arguments:
            before_image = capture_fs_snapshot(arguments[contract.fs_path_arg])
        elif contract.before_image_tool:
            bi_args = render_template(contract.before_image_args, args=arguments)
            bi_res = client.call_tool(contract.before_image_tool, bi_args)
            before_image = extract_json_from_mcp_result(bi_res)

        try:
            res = client.call_tool(tool_name, arguments)
        except UpstreamMCPError as exc:
            if self.registry.auto_rollback_on_error:
                rb = self.executor.rollback(
                    self.tx_id, client=client, final_status="auto_rolled_back"
                )
                return {
                    "content": [
                        {
                            "type": "text",
                            "text": json.dumps(
                                {"error": str(exc), "sagagate_auto_rollback": rb}
                            ),
                        }
                    ],
                    "isError": True,
                }
            raise

        if res.get("isError"):
            if self.registry.auto_rollback_on_error:
                rb = self.executor.rollback(
                    self.tx_id, client=client, final_status="auto_rolled_back"
                )
                res_content = list(res.get("content", []))
                res_content.append(
                    {"type": "text", "text": json.dumps({"sagagate_auto_rollback": rb})}
                )
                return {"content": res_content, "isError": True}
            return res

        result_json = extract_json_from_mcp_result(res)
        inverse_args = render_template(
            contract.inverse_args,
            args=arguments,
            result=result_json,
            before=before_image,
        )
        self.ledger.record_step(
            tx_id=self.tx_id,
            tool_name=tool_name,
            mode="compensatable",
            args=arguments,
            before_image=before_image,
            inverse_tool=contract.compensate_tool,
            inverse_args=inverse_args,
            result=result_json,
        )
        return res
