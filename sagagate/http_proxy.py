"""Streamable HTTP MCP Intercepting Proxy for SagaGate."""

from __future__ import annotations

import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from sagagate.contracts import ContractRegistry
from sagagate.executor import UpstreamHTTPClient
from sagagate.ledger import ShadowLedger
from sagagate.router import SagaToolRouter


class SagaHTTPProxyServer(ThreadingHTTPServer):
    allow_reuse_address = True

    def __init__(
        self,
        server_address: tuple[str, int],
        router: SagaToolRouter,
        upstream_url: str,
    ) -> None:
        self.router = router
        self.upstream_url = upstream_url
        super().__init__(server_address, _MCPRequestHandler)


class _MCPRequestHandler(BaseHTTPRequestHandler):
    server: SagaHTTPProxyServer

    def log_message(self, format: str, *args: Any) -> None:
        return None

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length).decode("utf-8")
        try:
            msg = json.loads(raw)
        except json.JSONDecodeError as exc:
            self._send_json(
                400,
                {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": str(exc)}},
            )
            return

        method = msg.get("method", "")
        req_id = msg.get("id")
        params = msg.get("params")
        client = UpstreamHTTPClient(self.server.upstream_url)

        if req_id is None:
            client.notify(method, params)
            self.send_response(202)
            self.end_headers()
            return

        try:
            result = self.server.router.handle_request(client, method, params)
            payload: dict[str, Any] = {"jsonrpc": "2.0", "id": req_id, "result": result}
        except Exception as exc:
            payload = {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32000, "message": str(exc)},
            }

        self._send_json(200, payload)

    def _send_json(self, status: int, body: dict[str, Any]) -> None:
        encoded = json.dumps(body).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)


def run_http_proxy(
    tx_id: str,
    registry: ContractRegistry,
    ledger: ShadowLedger,
    listen: str,
    upstream_url: str,
    tx_description: str = "",
    ttl_seconds: int | None = None,
) -> None:
    host, port_str = listen.rsplit(":", 1)
    router = SagaToolRouter(
        tx_id=tx_id,
        registry=registry,
        ledger=ledger,
        tx_description=tx_description,
        ttl_seconds=ttl_seconds,
    )
    server = SagaHTTPProxyServer((host, int(port_str)), router, upstream_url)
    try:
        server.serve_forever()
    finally:
        server.server_close()
