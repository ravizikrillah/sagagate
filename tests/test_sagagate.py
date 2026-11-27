"""End-to-end tests for SagaGate proxy, Shadow Ledger, Outbox, Commit, and Rollback."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEMO_SERVER = ROOT / "examples" / "demo_server.py"
CONTRACTS = ROOT / "examples" / "sagagate.yaml"


def _run_proxy_session(
    db_path: Path,
    state_path: Path,
    tx_id: str,
    requests: list[dict],
) -> list[dict]:
    cmd = [
        sys.executable,
        "-m",
        "sagagate.cli",
        "--db",
        str(db_path),
        "proxy",
        "--tx",
        tx_id,
        "--contracts",
        str(CONTRACTS),
        "--",
        sys.executable,
        str(DEMO_SERVER),
        "--state",
        str(state_path),
    ]
    stdin_data = "\n".join(json.dumps(r) for r in requests) + "\n"
    proc = subprocess.run(
        cmd,
        cwd=str(ROOT),
        input=stdin_data,
        text=True,
        capture_output=True,
        check=True,
    )
    return [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]


def _run_cli(db_path: Path, args: list[str]) -> dict:
    cmd = [sys.executable, "-m", "sagagate.cli", "--db", str(db_path), *args]
    proc = subprocess.run(
        cmd,
        cwd=str(ROOT),
        text=True,
        capture_output=True,
        check=True,
    )
    return json.loads(proc.stdout)


def test_full_saga_stage_and_commit(tmp_path: Path) -> None:
    db_path = tmp_path / "ledger.db"
    state_path = tmp_path / "state.json"
    config_file = tmp_path / "app.conf"
    config_file.write_text("OLD_CONFIG=1\n", encoding="utf-8")

    reqs = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {
                "name": "infra_apply",
                "arguments": {"resource": "rds-prod"},
            },
        },
        {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {
                "name": "fs_write_file",
                "arguments": {"path": str(config_file), "content": "NEW_CONFIG=2\n"},
            },
        },
        {
            "jsonrpc": "2.0",
            "id": 5,
            "method": "tools/call",
            "params": {
                "name": "db_insert_record",
                "arguments": {"table": "users", "name": "alice"},
            },
        },
        {
            "jsonrpc": "2.0",
            "id": 6,
            "method": "tools/call",
            "params": {
                "name": "send_slack_alert",
                "arguments": {"message": "Deploy completed!"},
            },
        },
    ]

    responses = _run_proxy_session(db_path, state_path, "tx-commit-1", reqs)
    assert len(responses) == 6

    # tools/list should be annotated with SagaGate modes
    tools = {t["name"]: t for t in responses[1]["result"]["tools"]}
    assert "[SagaGate: irreversible]" in tools["send_slack_alert"]["description"]

    # infra_apply forced into dry_run
    infra_res = json.loads(responses[2]["result"]["content"][0]["text"])
    assert infra_res["dry_run"] is True
    assert infra_res["applied"] is False

    # send_slack_alert staged in Outbox, NOT executed yet
    slack_receipt = json.loads(responses[5]["result"]["content"][0]["text"])
    assert slack_receipt["status"] == "staged_pending_commit"
    state_before_commit = json.loads(state_path.read_text(encoding="utf-8"))
    assert state_before_commit["alerts"] == []
    assert len(state_before_commit["records"]) == 1

    # Status shows Unified Impact Bundle
    bundle = _run_cli(db_path, ["status", "tx-commit-1"])
    assert bundle["summary"]["compensatable_steps"] == 2
    assert bundle["summary"]["dry_run_steps"] == 1
    assert bundle["summary"]["staged_outbox_items"] == 1

    # Commit flushes Outbox
    commit_res = _run_cli(
        db_path,
        [
            "commit",
            "tx-commit-1",
            "--",
            sys.executable,
            str(DEMO_SERVER),
            "--state",
            str(state_path),
        ],
    )
    assert commit_res["status"] == "committed"
    assert commit_res["flushed_outbox_count"] == 1

    state_after_commit = json.loads(state_path.read_text(encoding="utf-8"))
    assert state_after_commit["alerts"] == ["Deploy completed!"]


def test_manual_rollback_restores_fs_and_db_and_cancels_outbox(tmp_path: Path) -> None:
    db_path = tmp_path / "ledger.db"
    state_path = tmp_path / "state.json"
    existing_file = tmp_path / "service.env"
    existing_file.write_text("PORT=8080\n", encoding="utf-8")
    new_file = tmp_path / "temp_flag.txt"

    reqs = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {
                "name": "fs_write_file",
                "arguments": {"path": str(existing_file), "content": "PORT=9999\n"},
            },
        },
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {
                "name": "fs_write_file",
                "arguments": {"path": str(new_file), "content": "TEMP=1\n"},
            },
        },
        {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {
                "name": "db_insert_record",
                "arguments": {"table": "orders", "name": "ord-99"},
            },
        },
        {
            "jsonrpc": "2.0",
            "id": 5,
            "method": "tools/call",
            "params": {
                "name": "send_slack_alert",
                "arguments": {"message": "Should never be sent"},
            },
        },
    ]

    _run_proxy_session(db_path, state_path, "tx-rb-1", reqs)
    assert existing_file.read_text(encoding="utf-8") == "PORT=9999\n"
    assert new_file.exists()

    rb_res = _run_cli(
        db_path,
        [
            "rollback",
            "tx-rb-1",
            "--",
            sys.executable,
            str(DEMO_SERVER),
            "--state",
            str(state_path),
        ],
    )
    assert rb_res["status"] == "rolled_back"
    assert rb_res["cancelled_outbox_count"] == 1
    assert rb_res["compensated_steps_count"] == 3

    # Files restored & deleted cleanly
    assert existing_file.read_text(encoding="utf-8") == "PORT=8080\n"
    assert not new_file.exists()

    # DB record deleted & Slack alert never sent
    state_after = json.loads(state_path.read_text(encoding="utf-8"))
    assert state_after["records"] == {}
    assert state_after["alerts"] == []


def test_auto_rollback_on_mid_saga_failure(tmp_path: Path) -> None:
    db_path = tmp_path / "ledger.db"
    state_path = tmp_path / "state.json"
    target_file = tmp_path / "config.json"
    target_file.write_text('{"ok": true}', encoding="utf-8")

    reqs = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {
                "name": "fs_write_file",
                "arguments": {"path": str(target_file), "content": '{"ok": false}'},
            },
        },
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {
                "name": "db_insert_record",
                "arguments": {"table": "audit", "name": "entry-1"},
            },
        },
        {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {"name": "failing_step", "arguments": {}},
        },
    ]

    responses = _run_proxy_session(db_path, state_path, "tx-fail-1", reqs)
    fail_res = responses[3]["result"]
    assert fail_res["isError"] is True

    # Auto-rollback should have restored config.json and deleted DB record
    assert target_file.read_text(encoding="utf-8") == '{"ok": true}'
    state_after = json.loads(state_path.read_text(encoding="utf-8"))
    assert state_after["records"] == {}

    bundle = _run_cli(db_path, ["status", "tx-fail-1"])
    assert bundle["transaction"]["status"] == "auto_rolled_back"


def test_before_image_tool_restores_previous_record_on_rollback(tmp_path: Path) -> None:
    db_path = tmp_path / "ledger.db"
    state_path = tmp_path / "state.json"
    state_path.write_text(
        json.dumps(
            {"records": {"rec-1": {"table": "users", "name": "alice"}}, "alerts": [], "next_id": 2}
        ),
        encoding="utf-8",
    )

    reqs = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": "db_update_record", "arguments": {"id": "rec-1", "name": "bob"}},
        },
    ]
    _run_proxy_session(db_path, state_path, "tx-bi-1", reqs)
    assert json.loads(state_path.read_text(encoding="utf-8"))["records"]["rec-1"]["name"] == "bob"

    _run_cli(
        db_path,
        ["rollback", "tx-bi-1", "--", sys.executable, str(DEMO_SERVER), "--state", str(state_path)],
    )
    assert json.loads(state_path.read_text(encoding="utf-8"))["records"]["rec-1"]["name"] == "alice"


def test_resource_lock_blocks_concurrent_open_tx_and_releases_on_commit(tmp_path: Path) -> None:
    db_path = tmp_path / "ledger.db"
    state_path = tmp_path / "state.json"
    locked_file = tmp_path / "shared.conf"
    locked_file.write_text("V=1\n", encoding="utf-8")

    # tx-lock-1 acquires fs lock on shared.conf and stays open
    _run_proxy_session(
        db_path,
        state_path,
        "tx-lock-1",
        [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "fs_write_file", "arguments": {"path": str(locked_file), "content": "V=2\n"}},
            },
        ],
    )

    # tx-lock-2 tries to write the same file while tx-lock-1 is open -> blocked
    res2 = _run_proxy_session(
        db_path,
        state_path,
        "tx-lock-2",
        [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "fs_write_file", "arguments": {"path": str(locked_file), "content": "V=3\n"}},
            },
        ],
    )
    assert res2[1]["result"]["isError"] is True
    err_payload = json.loads(res2[1]["result"]["content"][0]["text"])
    assert err_payload["error"] == "resource_locked"
    assert err_payload["held_by_tx"] == "tx-lock-1"
    assert locked_file.read_text(encoding="utf-8") == "V=2\n"

    # Commit tx-lock-1 -> releases lock, so tx-lock-2 can proceed
    _run_cli(db_path, ["commit", "tx-lock-1"])
    res2_retry = _run_proxy_session(
        db_path,
        state_path,
        "tx-lock-2",
        [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "fs_write_file", "arguments": {"path": str(locked_file), "content": "V=3\n"}},
            },
        ],
    )
    assert res2_retry[1]["result"].get("isError", False) is False
    assert locked_file.read_text(encoding="utf-8") == "V=3\n"


def test_ttl_expiration_and_gc(tmp_path: Path) -> None:
    from sagagate.ledger import ShadowLedger

    db_path = tmp_path / "ledger.db"
    state_path = tmp_path / "state.json"

    _run_proxy_session(
        db_path,
        state_path,
        "tx-stale-1",
        [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "send_slack_alert", "arguments": {"message": "stale"}},
            },
        ],
    )

    gc_res = _run_cli(db_path, ["gc", "--max-age-seconds", "0"])
    assert gc_res["expired_count"] == 1
    assert gc_res["expired"][0]["cancelled_outbox_count"] == 1
    assert ShadowLedger(db_path).get_transaction("tx-stale-1")["status"] == "expired"


def test_review_command_non_interactive(tmp_path: Path) -> None:
    db_path = tmp_path / "ledger.db"
    state_path = tmp_path / "state.json"
    _run_proxy_session(
        db_path,
        state_path,
        "tx-rev-1",
        [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "send_slack_alert", "arguments": {"message": "reviewed!"}},
            },
        ],
    )

    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "sagagate.cli",
            "--db",
            str(db_path),
            "review",
            "tx-rev-1",
            "--decision",
            "commit",
            "--",
            sys.executable,
            str(DEMO_SERVER),
            "--state",
            str(state_path),
        ],
        cwd=str(ROOT),
        text=True,
        capture_output=True,
        check=True,
    )
    assert "SagaGate Review: tx-rev-1" in proc.stdout
    assert json.loads(state_path.read_text(encoding="utf-8"))["alerts"] == ["reviewed!"]


def test_streamable_http_proxy_stage_and_commit(tmp_path: Path) -> None:
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    from sagagate.contracts import ContractRegistry
    from sagagate.executor import SagaExecutor, UpstreamHTTPClient
    from sagagate.http_proxy import SagaHTTPProxyServer
    from sagagate.ledger import ShadowLedger
    from sagagate.router import SagaToolRouter

    sent_alerts: list[str] = []

    class MockUpstreamHTTP(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            return None

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            msg = json.loads(self.rfile.read(length).decode("utf-8"))
            req_id = msg.get("id")
            if req_id is None:
                self.send_response(202)
                self.end_headers()
                return
            method = msg.get("method")
            params = msg.get("params") or {}
            if method == "initialize":
                res = {"protocolVersion": "2026-07-28", "capabilities": {"tools": {}}}
            elif method == "tools/call" and params.get("name") == "send_slack_alert":
                sent_alerts.append(params["arguments"]["message"])
                res = {"content": [{"type": "text", "text": '{"sent": true}'}]}
            else:
                res = {}
            body = json.dumps({"jsonrpc": "2.0", "id": req_id, "result": res}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    upstream_srv = ThreadingHTTPServer(("127.0.0.1", 0), MockUpstreamHTTP)
    up_port = upstream_srv.server_address[1]
    up_thread = threading.Thread(target=upstream_srv.serve_forever, daemon=True)
    up_thread.start()

    db_path = tmp_path / "http_ledger.db"
    ledger = ShadowLedger(db_path)
    registry = ContractRegistry.from_yaml(CONTRACTS)
    router = SagaToolRouter(tx_id="tx-http-1", registry=registry, ledger=ledger)
    upstream_url = f"http://127.0.0.1:{up_port}/mcp"

    proxy_srv = SagaHTTPProxyServer(("127.0.0.1", 0), router, upstream_url)
    proxy_port = proxy_srv.server_address[1]
    proxy_thread = threading.Thread(target=proxy_srv.serve_forever, daemon=True)
    proxy_thread.start()

    try:
        client = UpstreamHTTPClient(f"http://127.0.0.1:{proxy_port}/mcp")
        client.initialize()
        staged_res = client.call_tool("send_slack_alert", {"message": "http-staged"})
        receipt = json.loads(staged_res["content"][0]["text"])
        assert receipt["status"] == "staged_pending_commit"
        assert sent_alerts == []

        commit_res = SagaExecutor(ledger).commit("tx-http-1", upstream_url=upstream_url)
        assert commit_res["flushed_outbox_count"] == 1
        assert sent_alerts == ["http-staged"]
    finally:
        proxy_srv.shutdown()
        proxy_srv.server_close()
        upstream_srv.shutdown()
        upstream_srv.server_close()
