"""Command-line interface for SagaGate."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from sagagate.contracts import ContractRegistry
from sagagate.executor import SagaExecutor
from sagagate.ledger import ShadowLedger
from sagagate.proxy import SagaGateProxy


def _split_upstream(raw_cmd: list[str]) -> list[str]:
    if raw_cmd and raw_cmd[0] == "--":
        return raw_cmd[1:]
    return raw_cmd


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="sagagate",
        description="Transactional Dry-Run, Shadow Ledger & Compensating Rollback Proxy for AI Agents",
    )
    parser.add_argument(
        "--db",
        default=".sagagate/ledger.db",
        help="Path to SQLite Shadow Ledger database (default: .sagagate/ledger.db)",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    # proxy
    p_proxy = sub.add_parser("proxy", help="Run SagaGate as an MCP stdio proxy")
    p_proxy.add_argument("--tx", required=True, help="Transaction ID (e.g. tx-001)")
    p_proxy.add_argument(
        "--contracts", required=True, help="Path to sagagate.yaml contracts file"
    )
    p_proxy.add_argument("--desc", default="", help="Optional transaction description")
    p_proxy.add_argument(
        "upstream",
        nargs=argparse.REMAINDER,
        help="Upstream MCP server command after '--'",
    )

    # status
    p_status = sub.add_parser("status", help="Show Unified Impact Bundle for a tx")
    p_status.add_argument("tx_id", help="Transaction ID")

    # list
    sub.add_parser("list", help="List all recorded transactions")

    # commit
    p_commit = sub.add_parser("commit", help="Flush staged Outbox and commit tx")
    p_commit.add_argument("tx_id", help="Transaction ID")
    p_commit.add_argument(
        "upstream",
        nargs=argparse.REMAINDER,
        help="Upstream MCP server command after '--'",
    )

    # rollback
    p_rb = sub.add_parser("rollback", help="Cancel Outbox and run N..1 compensations")
    p_rb.add_argument("tx_id", help="Transaction ID")
    p_rb.add_argument(
        "upstream",
        nargs=argparse.REMAINDER,
        help="Upstream MCP server command after '--' (if inverse tools are needed)",
    )

    args = parser.parse_args(argv)
    ledger = ShadowLedger(Path(args.db))

    if args.command == "proxy":
        upstream = _split_upstream(args.upstream)
        if not upstream:
            parser.error("Upstream MCP command is required after '--'")
        registry = ContractRegistry.from_yaml(args.contracts)
        proxy = SagaGateProxy(
            tx_id=args.tx,
            registry=registry,
            ledger=ledger,
            upstream_cmd=upstream,
            tx_description=args.desc,
        )
        proxy.serve()
        return 0

    if args.command == "status":
        bundle = ledger.get_impact_bundle(args.tx_id)
        print(json.dumps(bundle, indent=2))
        return 0

    if args.command == "list":
        print(json.dumps(ledger.list_transactions(), indent=2))
        return 0

    executor = SagaExecutor(ledger)

    if args.command == "commit":
        upstream = _split_upstream(args.upstream)
        res = executor.commit(args.tx_id, upstream)
        print(json.dumps(res, indent=2))
        return 0

    if args.command == "rollback":
        upstream = _split_upstream(args.upstream)
        res = executor.rollback(args.tx_id, upstream_cmd=upstream or None)
        print(json.dumps(res, indent=2))
        return 0

    return 1


if __name__ == "__main__":
    sys.exit(main())
