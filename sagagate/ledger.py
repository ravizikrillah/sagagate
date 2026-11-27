"""SQLite WAL-backed Shadow Ledger and Outbox Staging Store for SagaGate."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass
class LedgerStep:
    id: int
    tx_id: str
    seq: int
    tool_name: str
    mode: str
    args: dict[str, Any]
    before_image: dict[str, Any] | None
    inverse_tool: str | None
    inverse_args: dict[str, Any] | None
    result: dict[str, Any] | None
    compensated: bool
    created_at: str


@dataclass
class OutboxItem:
    id: int
    tx_id: str
    seq: int
    tool_name: str
    args: dict[str, Any]
    synthetic_receipt: dict[str, Any]
    status: str
    flushed_result: dict[str, Any] | None
    created_at: str


class ShadowLedger:
    """Manages SagaTransactions, compensatable step logs, and staged outbox items."""

    def __init__(self, db_path: str | Path = ".sagagate/ledger.db") -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=10.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        return conn

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS transactions (
                    tx_id TEXT PRIMARY KEY,
                    description TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'open',
                    expires_at TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS resource_locks (
                    resource_key TEXT PRIMARY KEY,
                    tx_id TEXT NOT NULL REFERENCES transactions(tx_id),
                    acquired_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS ledger_steps (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    tx_id TEXT NOT NULL REFERENCES transactions(tx_id),
                    seq INTEGER NOT NULL,
                    tool_name TEXT NOT NULL,
                    mode TEXT NOT NULL,
                    args_json TEXT NOT NULL,
                    before_image_json TEXT,
                    inverse_tool TEXT,
                    inverse_args_json TEXT,
                    result_json TEXT,
                    compensated INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS outbox_items (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    tx_id TEXT NOT NULL REFERENCES transactions(tx_id),
                    seq INTEGER NOT NULL,
                    tool_name TEXT NOT NULL,
                    args_json TEXT NOT NULL,
                    synthetic_receipt_json TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'staged',
                    flushed_result_json TEXT,
                    created_at TEXT NOT NULL
                );
                """
            )
            cols = {
                r["name"]
                for r in conn.execute("PRAGMA table_info(transactions)").fetchall()
            }
            if "expires_at" not in cols:
                conn.execute("ALTER TABLE transactions ADD COLUMN expires_at TEXT")

    def ensure_transaction(
        self,
        tx_id: str,
        description: str = "",
        ttl_seconds: int | None = None,
    ) -> dict[str, Any]:
        now_dt = datetime.now(timezone.utc)
        now = now_dt.isoformat()
        expires_at = (
            (now_dt + timedelta(seconds=ttl_seconds)).isoformat()
            if ttl_seconds is not None and ttl_seconds > 0
            else None
        )
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM transactions WHERE tx_id = ?", (tx_id,)
            ).fetchone()
            if row is None:
                conn.execute(
                    """
                    INSERT INTO transactions (tx_id, description, status, expires_at, created_at, updated_at)
                    VALUES (?, ?, 'open', ?, ?, ?)
                    """,
                    (tx_id, description, expires_at, now, now),
                )
                row = conn.execute(
                    "SELECT * FROM transactions WHERE tx_id = ?", (tx_id,)
                ).fetchone()
            return dict(row)

    def get_transaction(self, tx_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM transactions WHERE tx_id = ?", (tx_id,)
            ).fetchone()
            return dict(row) if row else None

    def list_transactions(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM transactions ORDER BY created_at DESC"
            ).fetchall()
            return [dict(r) for r in rows]

    def next_seq(self, tx_id: str) -> int:
        with self._connect() as conn:
            s1 = conn.execute(
                "SELECT COALESCE(MAX(seq), 0) FROM ledger_steps WHERE tx_id = ?",
                (tx_id,),
            ).fetchone()[0]
            s2 = conn.execute(
                "SELECT COALESCE(MAX(seq), 0) FROM outbox_items WHERE tx_id = ?",
                (tx_id,),
            ).fetchone()[0]
            return max(s1, s2) + 1

    def record_step(
        self,
        tx_id: str,
        tool_name: str,
        mode: str,
        args: dict[str, Any],
        before_image: dict[str, Any] | None = None,
        inverse_tool: str | None = None,
        inverse_args: dict[str, Any] | None = None,
        result: dict[str, Any] | None = None,
    ) -> int:
        seq = self.next_seq(tx_id)
        now = _utc_now()
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO ledger_steps (
                    tx_id, seq, tool_name, mode, args_json, before_image_json,
                    inverse_tool, inverse_args_json, result_json, compensated, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?)
                """,
                (
                    tx_id,
                    seq,
                    tool_name,
                    mode,
                    json.dumps(args),
                    json.dumps(before_image) if before_image is not None else None,
                    inverse_tool,
                    json.dumps(inverse_args) if inverse_args is not None else None,
                    json.dumps(result) if result is not None else None,
                    now,
                ),
            )
            conn.execute(
                "UPDATE transactions SET updated_at = ? WHERE tx_id = ?", (now, tx_id)
            )
            return int(cur.lastrowid)

    def stage_outbox(
        self,
        tx_id: str,
        tool_name: str,
        args: dict[str, Any],
        synthetic_receipt: dict[str, Any],
    ) -> int:
        seq = self.next_seq(tx_id)
        now = _utc_now()
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO outbox_items (
                    tx_id, seq, tool_name, args_json, synthetic_receipt_json, status, created_at
                ) VALUES (?, ?, ?, ?, ?, 'staged', ?)
                """,
                (
                    tx_id,
                    seq,
                    tool_name,
                    json.dumps(args),
                    json.dumps(synthetic_receipt),
                    now,
                ),
            )
            conn.execute(
                "UPDATE transactions SET updated_at = ? WHERE tx_id = ?", (now, tx_id)
            )
            return int(cur.lastrowid)

    def get_steps(self, tx_id: str, reverse: bool = False) -> list[LedgerStep]:
        order = "DESC" if reverse else "ASC"
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM ledger_steps WHERE tx_id = ? ORDER BY seq {order}",
                (tx_id,),
            ).fetchall()
        return [
            LedgerStep(
                id=r["id"],
                tx_id=r["tx_id"],
                seq=r["seq"],
                tool_name=r["tool_name"],
                mode=r["mode"],
                args=json.loads(r["args_json"]),
                before_image=json.loads(r["before_image_json"])
                if r["before_image_json"]
                else None,
                inverse_tool=r["inverse_tool"],
                inverse_args=json.loads(r["inverse_args_json"])
                if r["inverse_args_json"]
                else None,
                result=json.loads(r["result_json"]) if r["result_json"] else None,
                compensated=bool(r["compensated"]),
                created_at=r["created_at"],
            )
            for r in rows
        ]

    def get_outbox_items(self, tx_id: str) -> list[OutboxItem]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM outbox_items WHERE tx_id = ? ORDER BY seq ASC",
                (tx_id,),
            ).fetchall()
        return [
            OutboxItem(
                id=r["id"],
                tx_id=r["tx_id"],
                seq=r["seq"],
                tool_name=r["tool_name"],
                args=json.loads(r["args_json"]),
                synthetic_receipt=json.loads(r["synthetic_receipt_json"]),
                status=r["status"],
                flushed_result=json.loads(r["flushed_result_json"])
                if r["flushed_result_json"]
                else None,
                created_at=r["created_at"],
            )
            for r in rows
        ]

    def mark_step_compensated(self, step_id: int) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE ledger_steps SET compensated = 1 WHERE id = ?", (step_id,)
            )

    def mark_outbox_flushed(self, item_id: int, result: dict[str, Any]) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE outbox_items SET status = 'flushed', flushed_result_json = ? WHERE id = ?",
                (json.dumps(result), item_id),
            )

    def cancel_staged_outbox(self, tx_id: str) -> int:
        with self._connect() as conn:
            cur = conn.execute(
                "UPDATE outbox_items SET status = 'cancelled' WHERE tx_id = ? AND status = 'staged'",
                (tx_id,),
            )
            return cur.rowcount

    def set_transaction_status(self, tx_id: str, status: str) -> None:
        now = _utc_now()
        with self._connect() as conn:
            conn.execute(
                "UPDATE transactions SET status = ?, updated_at = ? WHERE tx_id = ?",
                (status, now, tx_id),
            )
            if status in {"committed", "rolled_back", "auto_rolled_back", "expired"}:
                conn.execute("DELETE FROM resource_locks WHERE tx_id = ?", (tx_id,))

    def acquire_lock(self, tx_id: str, resource_key: str) -> tuple[bool, str | None]:
        """Acquires a lock on resource_key for tx_id. Returns (ok, holder_tx_id)."""
        now = _utc_now()
        with self._connect() as conn:
            row = conn.execute(
                "SELECT tx_id FROM resource_locks WHERE resource_key = ?",
                (resource_key,),
            ).fetchone()
            if row is not None:
                holder = row["tx_id"]
                if holder == tx_id:
                    return True, tx_id
                holder_tx = conn.execute(
                    "SELECT status FROM transactions WHERE tx_id = ?", (holder,)
                ).fetchone()
                if holder_tx and holder_tx["status"] == "open":
                    return False, holder
                conn.execute(
                    "DELETE FROM resource_locks WHERE resource_key = ?",
                    (resource_key,),
                )
            conn.execute(
                "INSERT INTO resource_locks (resource_key, tx_id, acquired_at) VALUES (?, ?, ?)",
                (resource_key, tx_id, now),
            )
            return True, tx_id

    def list_locks(self, tx_id: str | None = None) -> list[dict[str, Any]]:
        with self._connect() as conn:
            if tx_id:
                rows = conn.execute(
                    "SELECT * FROM resource_locks WHERE tx_id = ?", (tx_id,)
                ).fetchall()
            else:
                rows = conn.execute("SELECT * FROM resource_locks").fetchall()
            return [dict(r) for r in rows]

    def gc_expired(self, max_age_seconds: int | None = None) -> list[dict[str, Any]]:
        """Expires open transactions past expires_at or max_age_seconds, cancelling their outbox."""
        now_dt = datetime.now(timezone.utc)
        now = now_dt.isoformat()
        expired_list: list[dict[str, Any]] = []
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM transactions WHERE status = 'open'"
            ).fetchall()
            for r in rows:
                should_expire = False
                reason = ""
                if r["expires_at"] and r["expires_at"] <= now:
                    should_expire = True
                    reason = "ttl_elapsed"
                elif max_age_seconds is not None:
                    created_dt = datetime.fromisoformat(r["created_at"])
                    if (now_dt - created_dt).total_seconds() >= max_age_seconds:
                        should_expire = True
                        reason = "max_age_exceeded"
                if should_expire:
                    cancelled = conn.execute(
                        "UPDATE outbox_items SET status = 'cancelled' WHERE tx_id = ? AND status = 'staged'",
                        (r["tx_id"],),
                    ).rowcount
                    conn.execute(
                        "UPDATE transactions SET status = 'expired', updated_at = ? WHERE tx_id = ?",
                        (now, r["tx_id"]),
                    )
                    conn.execute(
                        "DELETE FROM resource_locks WHERE tx_id = ?", (r["tx_id"],)
                    )
                    expired_list.append(
                        {
                            "tx_id": r["tx_id"],
                            "reason": reason,
                            "cancelled_outbox_count": cancelled,
                        }
                    )
        return expired_list

    def get_impact_bundle(self, tx_id: str) -> dict[str, Any]:
        tx = self.get_transaction(tx_id)
        if tx is None:
            raise ValueError(f"Transaction '{tx_id}' not found")
        steps = self.get_steps(tx_id)
        outbox = self.get_outbox_items(tx_id)
        return {
            "transaction": tx,
            "summary": {
                "total_steps": len(steps),
                "compensatable_steps": sum(
                    1 for s in steps if s.mode == "compensatable" and not s.compensated
                ),
                "dry_run_steps": sum(1 for s in steps if s.mode == "native_dry_run"),
                "staged_outbox_items": sum(1 for o in outbox if o.status == "staged"),
            },
            "steps": [
                {
                    "seq": s.seq,
                    "tool": s.tool_name,
                    "mode": s.mode,
                    "args": s.args,
                    "has_before_image": s.before_image is not None,
                    "inverse_tool": s.inverse_tool,
                    "compensated": s.compensated,
                }
                for s in steps
            ],
            "outbox": [
                {
                    "id": o.id,
                    "seq": o.seq,
                    "tool": o.tool_name,
                    "args": o.args,
                    "status": o.status,
                }
                for o in outbox
            ],
        }
