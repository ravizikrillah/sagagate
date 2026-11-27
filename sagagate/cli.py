"""Command-line interface for SagaGate."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from sagagate.contracts import ContractRegistry
from sagagate.executor import SagaExecutor
from sagagate.http_proxy import run_http_proxy
from sagagate.ledger import ShadowLedger
from sagagate.proxy import SagaGateProxy


def _split_argv_on_dashdash(argv: list[str] | None) -> tuple[list[str], list[str]]:
    raw = list(argv) if argv is not None else sys.argv[1:]
    if "--" in raw:
        idx = raw.index("--")
        return raw[:idx], raw[idx + 1 :]
    return raw, []


def _print_review(ledger: ShadowLedger, tx_id: str) -> dict:
    bundle = ledger.get_impact_bundle(tx_id)
    tx = bundle["transaction"]
    summary = bundle["summary"]
    print(f"\n=== SagaGate Review: {tx_id} [{tx['status']}] ===")
    if tx.get("expires_at"):
        print(f"Expires at: {tx['expires_at']}")
    print(
        f"Steps: {summary['total_steps']} total | "
        f"{summary['compensatable_steps']} compensatable | "
        f"{summary['dry_run_steps']} dry-run | "
        f"{summary['staged_outbox_items']} staged outbox"
    )
    if bundle["steps"]:
        print("\n[Executed Steps]")
        for s in bundle["steps"]:
            undo = s["inverse_tool"] or ("fs_snapshot" if s["has_before_image"] else "-")
            print(f"  #{s['seq']} {s['tool']} ({s['mode']}) -> undo: {undo}")
    if bundle["outbox"]:
        print("\n[Staged Outbox (Irreversible)]")
        for o in bundle["outbox"]:
            print(f"  #{o['seq']} [{o['status']}] {o['tool']} args={json.dumps(o['args'])}")
    locks = ledger.list_locks(tx_id)
    if locks:
        print("\n[Active Resource Locks]")
        for lk in locks:
            print(f"  - {lk['resource_key']}")
    print("")
    return bundle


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

    # proxy (stdio)
    p_proxy = sub.add_parser("proxy", help="Run SagaGate as an MCP stdio proxy")
    p_proxy.add_argument("--tx", required=True, help="Transaction ID (e.g. tx-001)")
    p_proxy.add_argument("--contracts", required=True, help="Path to sagagate.yaml")
    p_proxy.add_argument("--desc", default="", help="Optional transaction description")
    p_proxy.add_argument("--ttl", type=int, default=None, help="Optional TTL in seconds")

    # proxy-http (Streamable HTTP)
    p_http = sub.add_parser("proxy-http", help="Run SagaGate as an MCP Streamable HTTP proxy")
    p_http.add_argument("--tx", required=True, help="Transaction ID")
    p_http.add_argument("--contracts", required=True, help="Path to sagagate.yaml")
    p_http.add_argument("--listen", default="127.0.0.1:8787", help="Host:port to bind")
    p_http.add_argument("--upstream-url", required=True, help="Upstream MCP HTTP endpoint")
    p_http.add_argument("--desc", default="", help="Optional transaction description")
    p_http.add_argument("--ttl", type=int, default=None, help="Optional TTL in seconds")

    # status
    p_status = sub.add_parser("status", help="Show Unified Impact Bundle as JSON")
    p_status.add_argument("tx_id", help="Transaction ID")

    # review
    p_review = sub.add_parser("review", help="Human-friendly review and commit/rollback prompt")
    p_review.add_argument("tx_id", help="Transaction ID")
    p_review.add_argument("--upstream-url", default=None, help="Upstream HTTP MCP URL")
    p_review.add_argument(
        "--decision",
        choices=["commit", "rollback", "quit"],
        default=None,
        help="Non-interactive decision for automation/CI",
    )

    # list
    sub.add_parser("list", help="List all recorded transactions")

    # gc
    p_gc = sub.add_parser("gc", help="Expire stale open transactions and cancel their Outbox")
    p_gc.add_argument(
        "--max-age-seconds",
        type=int,
        default=None,
        help="Also expire open transactions older than N seconds",
    )

    # commit
    p_commit = sub.add_parser("commit", help="Flush staged Outbox and commit tx")
    p_commit.add_argument("tx_id", help="Transaction ID")
    p_commit.add_argument("--upstream-url", default=None, help="Upstream HTTP MCP URL")

    # rollback
    p_rb = sub.add_parser("rollback", help="Cancel Outbox and run N..1 compensations")
    p_rb.add_argument("tx_id", help="Transaction ID")
    p_rb.add_argument("--upstream-url", default=None, help="Upstream HTTP MCP URL")

    cli_argv, upstream = _split_argv_on_dashdash(argv)
    args = parser.parse_args(cli_argv)
    ledger = ShadowLedger(Path(args.db))

    if args.command == "proxy":
        if not upstream:
            parser.error("Upstream MCP command is required after '--'")
        registry = ContractRegistry.from_yaml(args.contracts)
        proxy = SagaGateProxy(
            tx_id=args.tx,
            registry=registry,
            ledger=ledger,
            upstream_cmd=upstream,
            tx_description=args.desc,
            ttl_seconds=args.ttl,
        )
        proxy.serve()
        return 0

    if args.command == "proxy-http":
        registry = ContractRegistry.from_yaml(args.contracts)
        run_http_proxy(
            tx_id=args.tx,
            registry=registry,
            ledger=ledger,
            listen=args.listen,
            upstream_url=args.upstream_url,
            tx_description=args.desc,
            ttl_seconds=args.ttl,
        )
        return 0

    if args.command == "status":
        print(json.dumps(ledger.get_impact_bundle(args.tx_id), indent=2))
        return 0

    if args.command == "list":
        print(json.dumps(ledger.list_transactions(), indent=2))
        return 0

    if args.command == "gc":
        expired = ledger.gc_expired(max_age_seconds=args.max_age_seconds)
        print(json.dumps({"expired_count": len(expired), "expired": expired}, indent=2))
        return 0

    executor = SagaExecutor(ledger)

    if args.command == "review":
        _print_review(ledger, args.tx_id)
        decision = args.decision
        if decision is None:
            choice = input("Choose action: [c]ommit / [r]ollback / [q]uit: ").strip().lower()
            decision = {"c": "commit", "commit": "commit", "r": "rollback", "rollback": "rollback"}.get(
                choice, "quit"
            )
        if decision == "quit":
            return 0
        if decision == "commit":
            res = executor.commit(args.tx_id, upstream_cmd=upstream or None, upstream_url=args.upstream_url)
        else:
            res = executor.rollback(args.tx_id, upstream_cmd=upstream or None, upstream_url=args.upstream_url)
        print(json.dumps(res, indent=2))
        return 0

    if args.command == "commit":
        res = executor.commit(args.tx_id, upstream_cmd=upstream or None, upstream_url=args.upstream_url)
        print(json.dumps(res, indent=2))
        return 0

    if args.command == "rollback":
        res = executor.rollback(args.tx_id, upstream_cmd=upstream or None, upstream_url=args.upstream_url)
        print(json.dumps(res, indent=2))
        return 0

    return 1


if __name__ == "__main__":
    sys.exit(main())
