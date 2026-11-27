"""MCP stdio Intercepting Proxy for SagaGate."""

from __future__ import annotations

import json
import sys
from typing import Any, TextIO

from sagagate.contracts import ContractRegistry, render_template
from sagagate.executor import (
    SagaExecutor,
    UpstreamMCPClient,
    UpstreamMCPError,
    capture_fs_snapshot,
    extract_json_from_mcp_result,
)
from sagagate.ledger import ShadowLedger


class SagaGateProxy:
    """Intercepts MCP stdio JSON-RPC 2.0 requests and enforces SagaGate contracts."""

    def __init__(
        self,
        tx_id: str,
        registry: ContractRegistry,
        ledger: ShadowLedger,
        upstream_cmd: list[str],
        tx_description: str = "",
    ) -> None:
        self.tx_id = tx_id
        self.registry = registry
        self.ledger = ledger
        self.upstream_cmd = upstream_cmd
        self.executor = SagaExecutor(ledger)
        self.ledger.ensure_transaction(tx_id, description=tx_description)

    def _handle_tools_list(
        self, client: UpstreamMCPClient, params: dict[str, Any] | None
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
        self, client: UpstreamMCPClient, params: dict[str, Any]
    ) -> dict[str, Any]:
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
                                {
                                    "error": str(exc),
                                    "sagagate_auto_rollback": rb,
                                }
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
                    {
                        "type": "text",
                        "text": json.dumps({"sagagate_auto_rollback": rb}),
                    }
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

    def serve(
        self,
        in_stream: TextIO | None = None,
        out_stream: TextIO | None = None,
    ) -> None:
        stdin = in_stream or sys.stdin
        stdout = out_stream or sys.stdout

        with UpstreamMCPClient(self.upstream_cmd) as client:
            for raw_line in stdin:
                line = raw_line.strip()
                if not line:
                    continue
                msg = json.loads(line)
                method = msg.get("method", "")
                req_id = msg.get("id")
                params = msg.get("params")

                # Notification (no id)
                if req_id is None:
                    client.notify(method, params)
                    continue

                try:
                    if method == "tools/list":
                        result = self._handle_tools_list(client, params)
                    elif method == "tools/call":
                        result = self._handle_tools_call(client, params or {})
                    else:
                        result = client.request(method, params)
                    response: dict[str, Any] = {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": result,
                    }
                except Exception as exc:
                    response = {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "error": {"code": -32000, "message": str(exc)},
                    }

                stdout.write(json.dumps(response) + "\n")
                stdout.flush()
