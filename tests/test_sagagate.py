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
