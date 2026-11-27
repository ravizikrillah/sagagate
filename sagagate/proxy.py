"""MCP stdio Intercepting Proxy for SagaGate."""

from __future__ import annotations

import json
import sys
from typing import Any, TextIO

from sagagate.contracts import ContractRegistry
from sagagate.executor import UpstreamMCPClient
from sagagate.ledger import ShadowLedger
from sagagate.router import SagaToolRouter


class SagaGateProxy:
    """Intercepts MCP stdio JSON-RPC 2.0 requests and enforces SagaGate contracts."""

    def __init__(
        self,
        tx_id: str,
        registry: ContractRegistry,
        ledger: ShadowLedger,
        upstream_cmd: list[str],
        tx_description: str = "",
        ttl_seconds: int | None = None,
    ) -> None:
        self.upstream_cmd = upstream_cmd
        self.router = SagaToolRouter(
            tx_id=tx_id,
            registry=registry,
            ledger=ledger,
            tx_description=tx_description,
            ttl_seconds=ttl_seconds,
        )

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

                if req_id is None:
                    client.notify(method, params)
                    continue

                try:
                    result = self.router.handle_request(client, method, params)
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
